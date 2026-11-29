"""Native audio engine — GStreamer capture + playback owned by the desktop app.

The WebView NEVER sees a microphone: capture, device selection, STT uploads,
TTS fetch + playback, error recovery and the live mouth envelope all live here
(card C: capture/playback "controlled by the desktop application/native audio
layer").

One capture owner per app (card B): push-to-talk and the hands-free channel
share a single mic pipeline; a lane that already holds it cannot be
double-opened, and lane hide / mute / quit stop it definitively. STT and TTS
run on worker threads; the WAV pump of TtsPlayer lives on the GLib main loop.

Contracts (live-verified 2026-10-20):
  POST {sidecar}/transcribe  multipart audio=<wav> (+optional engine field)
      -> {ok,text,engine,requested_engine,model} | {ok:false,error}
  POST {sidecar}/speak  {text,voice?,engine?,lane} -> WAV | 204 | 502 | 503,
      X-TTS-Engine header = engine that actually ran
  GET  {sidecar}/tts_health -> {ok, engine, available}
"""
from __future__ import annotations

import io
import json
import logging
import re
import subprocess
import threading
import time
import uuid
import wave
from typing import Callable, Optional
from urllib.request import Request, urlopen

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from . import devices as devices_mod
from . import timing

log = logging.getLogger("heads.audio")

SAMPLE_RATE = 16000
CHANNELS = 1
RMS_THRESHOLD_DEFAULT = 0.020
BYTES_PER_S = SAMPLE_RATE * 2 * CHANNELS

# ---- bounded capture (card F): an open channel keeps only the pre-roll, the
# utterance being recorded and an owned push-to-talk window — never the whole
# session. 16 kHz mono s16 is ~110 MiB/hour; the old list grew by exactly that.
PREROLL_S = 0.5                 # audio kept before a detected speech start
MAX_UTTERANCE_S = 300.0         # default: one message longer than this is sent as is
# Settings bound (cfg audio.max_utterance_s). Measured 2026-10-25 through /transcribe
# (parakeet): 1 min -> 5 s, 3 min -> 15 s, 5 min -> 26 s, all words back; 10 min stays
# inside _stt_request's 120 s timeout and the sidecar's 25 MB upload cap (~13 min).
MAX_UTTERANCE_RANGE_S = (30.0, 600.0)
# ---- honest microphone state (card B): DATA arrival is tracked apart from
# voice activity. Quiet PCM is "listening"; only missing buffers are a stall.
NO_DATA_STALL_S = 2.0           # open capture with no buffer at all for this long
DIGITAL_SILENCE_S = 4.0         # exact zeros this long: muted at the source
# ---- voice barge-in during speech (card D). There is no echo canceller on
# this host (no webrtcdsp, no PipeWire echo-cancel module, and this app never
# loads one), so the gate compares the microphone with what WE are playing:
# input must beat the learned speaker->mic coupling by a margin, for a sustained
# run, before it counts as the operator's voice.
BARGE_MIN_FACTOR = 1.5          # x vad_on_rms while the head is talking
BARGE_ECHO_MARGIN = 2.5         # x (coupling * recent output level)
BARGE_TICKS = 3                 # consecutive 80 ms ticks (~240 ms of voice)
ECHO_TAIL_S = 0.8               # gate stays on this long after playback ends
ECHO_WINDOW_S = 0.45            # recent output level window (sink latency)

# ---- per-engine lip-sync lanes. KOKORO'S ROUTE IS FROZEN: nothing in this
# block runs for it, and its speak path is byte-for-byte what it was.
# Chatterbox makes the WHOLE reply before its first sample (2.3 s median,
# 9.6 s worst on this host), while the head enters "talking" the moment the
# request goes out. With no audio envelope arriving, the 3D model falls back
# to its procedural flap, so the mouth moved for seconds with no voice. The
# Chatterbox lane posts a closed-mouth envelope (0.0) until the first sample
# is pushed; from then on the real envelope drives the mouth, as for Kokoro.
MOUTH_HOLD_ENGINES = frozenset({"chatterbox"})
MOUTH_HOLD_PERIOD_S = 0.1       # < the avatar's 0.22 s envelope-freshness window


# --------------------------------------------------------------------- utils
def response_header(headers, name: str) -> str:
    """Read an HTTP response header without relying on its casing."""
    wanted = str(name).lower()
    try:
        for key, value in headers.items():
            if str(key).lower() == wanted:
                return str(value).strip()
    except Exception:
        pass
    return ""


def resolve_tts_identity(engine: str, lane_voice: str, default_voice: str) -> tuple[str, str]:
    """Return the concrete engine/voice pair sent to the pinned sidecar path."""
    return str(engine or "kokoro").strip().lower(), str(lane_voice or default_voice or "").strip()


def pinned_tts_payload(text: str, lane: str, engine: str, voice: str) -> dict:
    """Build a no-fallback sidecar request with both selected identities explicit."""
    return {"text": text, "lane": lane, "engine": engine, "voice": voice}


def tts_engine_matches(headers, expected: str) -> bool:
    return response_header(headers, "X-TTS-Engine").lower() == str(expected or "").lower()


def _set_communication_role(src) -> None:
    """Tag a pulsesrc stream like a browser call (media.role=Communication)."""
    try:
        st = Gst.Structure.new_from_string("props,media.role=Communication")
        src.set_property("stream-properties", st)
    except Exception:
        log.debug("could not set media.role", exc_info=True)


def _release_pipe(pipe) -> None:
    def run():
        try:
            pipe.send_state(Gst.State.NULL)
        except Exception:
            try:
                pipe.set_state(Gst.State.NULL)
            except Exception:
                pass
    threading.Thread(target=run, daemon=True, name="pipe-release").start()


def _pactl_short(kind: str) -> list[str]:
    try:
        return subprocess.run(["pactl", "list", "short", kind], capture_output=True,
                              text=True, timeout=3).stdout.splitlines()
    except Exception:
        return []


def _span_label(seconds: float) -> str:
    """'45 s', '1 min', '2.5 min' — how the Settings choices name a length."""
    if seconds < 60:
        return f"{int(seconds)} s"
    mins = seconds / 60.0
    return f"{int(mins)} min" if mins == int(mins) else f"{mins:.1f} min"


def rms_i16(pcm: bytes) -> float:
    n = len(pcm) // 2
    if n <= 0:
        return 0.0
    samples = memoryview(pcm).cast("h")
    step = max(1, n // 2048)
    acc = cnt = 0
    for i in range(0, n, step):
        v = samples[i]
        acc += v * v
        cnt += 1
    return ((acc / cnt) ** 0.5) / 32768.0 if cnt else 0.0


def is_digital_silence(pcm: bytes) -> bool:
    """Exact zeros. A live microphone always has a noise floor; a source that
    is muted (in PipeWire or by a hardware switch) delivers pure zeros."""
    return bool(pcm) and not pcm.strip(b"\x00")


# ---------------------------------------------------- bounded capture buffer
# cap["samples"] holds the RETAINED buffers only; cap["base"] is the absolute
# index of samples[0]. Every index the engine keeps (a segment start, a
# push-to-talk start) is absolute, so dropping consumed audio from the front
# never moves an utterance boundary. Test doubles that build a bare
# {"owner", "samples"} dict keep working: base defaults to 0, no lock needed.
class _NoLock:
    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _cap_lock(cap):
    return cap.get("lock") or _NoLock()


def cap_end(cap) -> int:
    """Absolute index one past the newest retained buffer."""
    return int(cap.get("base", 0)) + len(cap["samples"])


def cap_slice(cap, start_abs: int, end_abs: int | None = None) -> bytes:
    with _cap_lock(cap):
        base = int(cap.get("base", 0))
        lo = max(0, int(start_abs) - base)
        hi = None if end_abs is None else max(lo, int(end_abs) - base)
        return b"".join(cap["samples"][lo:hi])


def cap_preroll_start(cap, seconds: float = PREROLL_S) -> int:
    """Absolute index that keeps about `seconds` of the newest audio."""
    want = int(seconds * BYTES_PER_S)
    with _cap_lock(cap):
        samples = cap["samples"]
        got, i = 0, len(samples)
        while i > 0 and got < want:
            i -= 1
            got += len(samples[i])
        return int(cap.get("base", 0)) + i


def cap_trim(cap, keep_from_abs: int) -> int:
    """Drop every retained buffer before `keep_from_abs`; returns bytes freed."""
    with _cap_lock(cap):
        base = int(cap.get("base", 0))
        n = min(len(cap["samples"]), max(0, int(keep_from_abs) - base))
        if n <= 0:
            return 0
        freed = sum(len(b) for b in cap["samples"][:n])
        del cap["samples"][:n]
        cap["base"] = base + n
        cap["bytes"] = max(0, int(cap.get("bytes", 0)) - freed)
        return freed


def cap_retained_bytes(cap) -> int:
    if "bytes" in cap:
        return int(cap["bytes"])
    return sum(len(b) for b in cap.get("samples") or [])


def pcm_to_wav(pcm: bytes, rate: int = SAMPLE_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(CHANNELS)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def wav_to_mono_s16(data: bytes) -> tuple[bytes, int]:
    with wave.open(io.BytesIO(data), "rb") as w:
        rate, nch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if sw == 4:
        import array
        a = array.array("i")
        a.frombytes(raw[: len(raw) // 4 * 4])
        raw = array.array("h", (max(-32768, min(32767, v >> 16)) for v in a)).tobytes()
    elif sw != 2:
        raise ValueError(f"unsupported sample width {sw}")
    if nch > 1:
        import array
        a = array.array("h")
        a.frombytes(raw[: len(raw) // 2 * 2])
        raw = array.array("h", a[::nch]).tobytes()
    return raw, rate


def http_json(url: str, payload: dict | None = None, timeout: float = 10.0):
    data = json.dumps(payload).encode() if payload is not None else None
    req = Request(url, data=data,
                  headers={"Content-Type": "application/json"} if data else {},
                  method="POST" if data else "GET")
    with urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "{}")


def _multipart(field: str, filename: str, blob: bytes, extra: dict | None):
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (extra or {}).items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"'
                     f"\r\n\r\n{v}\r\n".encode())
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                  f'filename="{filename}"\r\nContent-Type: audio/wav\r\n\r\n').encode())
    parts.append(blob)
    parts.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def pulse_lists():
    def names(kind):
        try:
            out = subprocess.run(["pactl", "list", "short", kind],
                                 capture_output=True, text=True, timeout=4).stdout
            return [ln.split("\t")[1] for ln in out.splitlines() if ln.strip()]
        except Exception:
            return []
    def default(kind):
        try:
            return subprocess.run(["pactl", "get-default-" + kind],
                                  capture_output=True, text=True, timeout=4).stdout.strip()
        except Exception:
            return ""
    return names("sources"), names("sinks"), default("source"), default("sink")


def clean_speech(text: str) -> str:
    """Port of voice.js clean(): speak prose, not markdown syntax."""
    s = re.sub(r"```[\s\S]*?```", " . code block . ", str(text or ""))
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    s = re.sub(r"https?://\S+", " link ", s)
    s = re.sub(r"[*_#>|]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


FIRST_CLIP_MAX = 60      # chars: kokoro takes ~0.15 s + ~8 ms/char, so the
FIRST_CLIP_MIN = 18      # first clip is a short clause (~0.3-0.6 s to make)
SECOND_CLIP_MAX = 120    # made while the first plays; <=180 after that
_CLAUSE_END = re.compile(r"[,;:\u2014)]$|[.!?]+[\"')\]]*$")


def speech_chunks(text: str) -> list[str]:
    """Split a reply into clips so speech starts before the whole reply is
    synthesized (port of voice.js speechChunks, card E tuned): the FIRST clip
    ends at the first clause or sentence boundary between FIRST_CLIP_MIN and
    FIRST_CLIP_MAX characters (else at a word near the max); the next clip may
    be longer because it is synthesized while the first one plays; <=180 after.
    Words are never split and their order is kept."""
    words = str(text or "").split()
    out: list[str] = []
    buf = ""
    for word in words:
        n = len(out)
        limit = FIRST_CLIP_MAX if n == 0 else SECOND_CLIP_MAX if n == 1 else 180
        if buf and len(buf) + 1 + len(word) > limit:
            out.append(buf)
            buf = word
        else:
            buf = (buf + " " + word).strip()
        floor = FIRST_CLIP_MIN if len(out) == 0 else 50
        if len(buf) >= floor and _CLAUSE_END.search(buf) and (
                len(out) == 0 or re.search(r"[.!?]+[\"')\]]*$", buf)):
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return [c for c in out if c] or ([text] if text else [])


# ---------------------------------------------------------------- TTS player
STREAM_TAG = "hologramchat.stream"   # our own stream property (pulsesink overwrites media.name)


def sink_input_for(stream_name: str, dump: str | None = None) -> dict:
    """Where the sound server ACTUALLY routed our stream: {sink_index, mute,
    corked} for the sink-input tagged hologramchat.stream=`stream_name`, or {}.

    This exists because pulsesink device=<a vanished sink> does not fail
    under PipeWire — the stream lands on the default (measured live). The
    app therefore asks the server instead of assuming."""
    try:
        if dump is None:
            dump = subprocess.run(["pactl", "-f", "json", "list", "sink-inputs"],
                                  capture_output=True, text=True, timeout=3).stdout
        rows = json.loads(dump or "[]")
    except Exception:
        return {}
    for row in rows if isinstance(rows, list) else []:
        props = row.get("properties") or {}
        if props.get(STREAM_TAG) == stream_name:
            return {"sink_index": row.get("sink"), "mute": bool(row.get("mute")),
                    "corked": bool(row.get("corked"))}
    return {}


def sink_name_for_index(index, dump: str | None = None) -> str:
    try:
        if dump is None:
            dump = subprocess.run(["pactl", "list", "short", "sinks"],
                                  capture_output=True, text=True, timeout=3).stdout
        for ln in (dump or "").splitlines():
            parts = ln.split("\t")
            if len(parts) > 1 and parts[0].strip() == str(index):
                return parts[1].strip()
    except Exception:
        pass
    return ""


def sink_muted(name: str, out: str | None = None) -> bool:
    """The sound server's CURRENT mute flag for a sink (False when unknown)."""
    if not name:
        return False
    try:
        if out is None:
            out = subprocess.run(["pactl", "get-sink-mute", name], capture_output=True,
                                 text=True, timeout=3).stdout
        return out.strip().lower().endswith("yes")
    except Exception:
        return False


class PlaybackStream:
    """ONE output stream for a whole reply (card E): clips are fed in as they
    are synthesized and pushed through appsrc -> pulsesink on the chosen sink
    at real-time pace with a small lead, so there is no new pipeline (and no
    start-up gap) per clip. The mouth envelope is reported per pushed chunk.

    Endpoints recorded honestly, none of them called "heard":
      on_first_push      first bytes accepted by the output pipeline
      on_first_nonzero   first NON-SILENT chunk accepted
      on_sink_played     the sink's own playback position passed that first
                         non-silent sample (the sound server says it was played
                         to the device; acoustic onset is a separate external
                         measurement — qa/onset_probe.py)
    """

    CHUNK_MS = 30
    LEAD_S = 0.12
    # the output element; tests substitute "fakesink sync=true" (same clocking)
    SINK = "pulsesink name=out client-name=HologramChat"

    def __init__(self, device: str, rate: int, cancel: threading.Event,
                 on_rms=None, on_first_push=None, on_first_nonzero=None,
                 on_sink_played=None, stats: dict | None = None,
                 silence_rms: float = 0.004, stream_name: str = ""):
        self.device, self.rate, self.cancel = device, int(rate), cancel
        self.on_rms, self.on_first_push = on_rms, on_first_push
        self.on_first_nonzero, self.on_sink_played = on_first_nonzero, on_sink_played
        self.stats = stats if stats is not None else {}
        self.silence_rms = silence_rms
        self.stream_name = stream_name or f"hologramchat-tts-{uuid.uuid4().hex[:10]}"
        self._q: list[bytes] = []
        self._lock = threading.Lock()
        self._closed = False
        self.finished = None
        self.error = ""
        self._pipe = None
        self._appsrc = None
        self._t0 = None
        self._pushed = 0
        self._nonzero_pos_s = None
        self._played_seen = False

    @property
    def step(self) -> int:
        return max(2, int(self.rate * self.CHUNK_MS / 1000)) * 2

    def start(self):
        caps = f"audio/x-raw,format=S16LE,rate={self.rate},channels=1,layout=interleaved"
        props = f"props,{STREAM_TAG}={self.stream_name}"
        pulse = self.SINK.startswith("pulsesink")
        desc = ("appsrc name=src is-live=true block=false format=time ! audioconvert "
                "! audioresample ! audioconvert ! audio/x-raw ! " + self.SINK
                + (f' device="{self.device}"' if self.device and pulse else ""))
        pipe = Gst.parse_launch(desc)
        out = pipe.get_child_by_name("out")
        if pulse and out is not None:
            try:
                out.set_property("stream-properties", Gst.Structure.new_from_string(props))
            except Exception:
                log.debug("could not tag the playback stream", exc_info=True)
        appsrc = pipe.get_child_by_name("src")
        appsrc.set_property("caps", Gst.Caps.from_string(caps))
        bus = pipe.get_bus()
        bus.add_signal_watch()

        def on_err(_b, msg):
            if self.finished is None:
                self.error = str(msg.parse_error()[1])
                self.finished = "error"
        bus.connect("message::error", on_err)
        if pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.error = "the output stream could not start"
            self.finished = "error"
        self._pipe, self._appsrc = pipe, appsrc
        GLib.timeout_add(self.CHUNK_MS, self._pump)
        return self

    def feed(self, pcm: bytes):
        with self._lock:
            self._q.append(pcm)

    def close_input(self):
        self._closed = True

    def position_s(self):
        try:
            ok, pos = self._pipe.query_position(Gst.Format.TIME)
            return pos / Gst.SECOND if ok and pos >= 0 else None
        except Exception:
            return None

    def _next_chunk(self) -> bytes:
        with self._lock:
            if not self._q:
                return b""
            head = self._q[0]
            step = self.step
            if len(head) <= step:
                self._q.pop(0)
                return head
            self._q[0] = head[step:]
            return head[:step]

    def _pump(self):
        if self.finished is not None:
            return False
        if self.cancel.is_set():
            self.finished = "cancelled"
            return False
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        self._check_played()
        while True:
            pushed_s = self._pushed / (2.0 * self.rate)
            if pushed_s - (now - self._t0) >= self.LEAD_S:
                return True
            chunk = self._next_chunk()
            if not chunk:
                if self._closed:
                    self._drain_started = now
                    GLib.timeout_add(40, self._drain)
                    return False
                # waiting for the next synthesized clip: the clock keeps
                # running, so restart the lead window from now
                self._t0 = now - pushed_s
                return True
            buf = Gst.Buffer.new_allocate(None, len(chunk), None)
            buf.fill(0, chunk)
            r = self._appsrc.emit("push-buffer", buf)
            if r != Gst.FlowReturn.OK:
                self.finished = "flow-" + r.value_nick
                return False
            first = self._pushed == 0
            pos_s = self._pushed / (2.0 * self.rate)
            self._pushed += len(chunk)
            self.stats["pushed_bytes"] = self.stats.get("pushed_bytes", 0) + len(chunk)
            if first and self.on_first_push:
                try:
                    self.on_first_push(time.time())
                except Exception:
                    pass
            rms = rms_i16(chunk)
            if rms >= self.silence_rms and not self.stats.get("nonzero_seen"):
                self.stats["nonzero_seen"] = True
                self._nonzero_pos_s = pos_s
                if self.on_first_nonzero:
                    try:
                        self.on_first_nonzero(time.time())
                    except Exception:
                        pass
            if self.on_rms:
                try:
                    self.on_rms(rms)
                except Exception:
                    pass

    def _check_played(self):
        if self._played_seen or self._nonzero_pos_s is None:
            return
        pos = self.position_s()
        if pos is not None and pos >= self._nonzero_pos_s:
            self._played_seen = True
            self.stats["sink_played_pos_s"] = round(pos, 4)
            if self.on_sink_played:
                try:
                    self.on_sink_played(time.time(), pos)
                except Exception:
                    pass

    def _drain(self):
        """Let the sink play out what it holds before declaring done."""
        if self.finished is not None:
            return False
        if self.cancel.is_set():
            self.finished = "cancelled"
            return False
        self._check_played()
        pos = self.position_s()
        total = self._pushed / (2.0 * self.rate)
        waited = time.monotonic() - getattr(self, "_drain_started", time.monotonic())
        if (pos is not None and pos >= total - 0.02) or waited > 1.5:
            self.finished = "done"
            return False
        return True

    def wait(self, timeout_s: float = 300.0) -> str:
        """Block the WORKER thread (never the GUI) until the stream settles."""
        t0 = time.monotonic()
        while self.finished is None:
            if time.monotonic() - t0 > timeout_s:
                self.finished = "timeout"
                break
            time.sleep(0.02)
        self.stop()
        return self.finished or "interrupted"

    def stop(self):
        pipe, self._pipe = self._pipe, None
        if pipe is None:
            return
        try:
            self._appsrc.end_of_stream()
        except Exception:
            pass
        try:
            pipe.set_state(Gst.State.NULL)
        except Exception:
            pass


class WavPlayer:
    """Compatibility front for one-shot playback (Settings tests and older
    callers): one PlaybackStream fed a single clip."""

    CHUNK_MS = PlaybackStream.CHUNK_MS

    def __init__(self, device: str = ""):
        self.device = device

    def open(self, rate: int, cancel: threading.Event, **kw) -> PlaybackStream:
        return PlaybackStream(self.device, rate, cancel, **kw).start()

    def play(self, pcm: bytes, rate: int, on_rms, cancel: threading.Event,
             timeout_s: float = 300.0, on_first_push=None,
             on_first_nonzero=None, stats: dict | None = None,
             silence_rms: float = 0.004) -> str:
        st = self.open(rate, cancel, on_rms=on_rms,
                       on_first_push=(lambda w: on_first_push(w, {}))
                       if on_first_push else None,
                       on_first_nonzero=(lambda w: on_first_nonzero(w, {}))
                       if on_first_nonzero else None,
                       stats=stats, silence_rms=silence_rms)
        st.feed(pcm)
        st.close_input()
        return st.wait(timeout_s)


# ------------------------------------------------------------------- engine
class AudioEngine:
    MAX_SPEAK = 4000
    TTS_TIMEOUT_S = 20.0
    SLOW_MS_PER_CHAR = {"chatterbox": 40, "kokoro": 48}
    SLOW_TIMEOUT_MAX_S = 180.0

    def __init__(self, controller, cfg):
        self.ctrl = controller
        self.cfg = cfg
        Gst.init(None)
        self.player = WavPlayer()
        self._cap_lock = threading.Lock()
        self._cap = None                  # dict(pipe,samples,owner,start_t)
        self.levels = {"input": 0.0, "output": 0.0}
        self.devices = {"sources": [], "sinks": [], "default_source": "",
                        "default_sink": "", "inputs": [], "input_rows": [],
                        "output_rows": []}
        self.input_state = {}             # devices.choose_input() truth
        self.input_is_test = False        # explicit labelled test/loopback input
        self.input_busy_reason = ""       # why capture refused (for the UI)
        self._last_heard_at = 0.0         # last time the input had real signal
        self._last_heard_wall = 0.0       # paired CLOCK_REALTIME sample callback
        self._last_heard_buffer_s = 0.0   # duration represented by that PCM buffer
        self._last_heard_rms = 0.0        # measured RMS of the last loud buffer
        self._last_heard_threshold = 0.0  # RMS threshold used for that buffer
        self._last_heard_uncertainty_s = 0.0
        self._last_open_at = 0.0
        # card B: data arrival is NOT voice activity — tracked separately
        self._last_buffer_at = 0.0        # any PCM buffer at all (monotonic)
        self._buffers_seen = 0
        self._zero_since = 0.0            # start of an exact-zero run (0 = none)
        self.retained_peak = 0            # most PCM bytes ever retained (card F)
        # card D: what WE are playing, so the mic can be told apart from echo
        self._out_levels = []             # [(monotonic, rms)] recent output chunks
        self._out_last_at = 0.0           # last output chunk pushed (monotonic)
        self._echo_coupling = {}          # output device -> learned mic/out ratio
        self._spoken = {}                 # lane -> {"text","start","end"} (echo text)
        self._clip_ctx = {}               # lane -> context for the next clip
        self.on_transcript: "Optional[Callable]" = None   # fn(lane, text, meta, tag)
        self.on_error: "Optional[Callable]" = None        # fn(lane, code, message)
        self._ptt_started = 0.0
        self._ptt_lane = None
        self._chan = {}                   # lane -> channel runtime dict
        self._speaking = {}               # lane -> {"cancel": Event}
        self._level_at = 0.0
        from Xlib import display as _xd
        self._watch_dpy = _xd.Display()
        self._dev_id = GLib.timeout_add_seconds(2, self._poll_devices)
        self._poll_devices()

    # ---------------------------------------------------------------- state
    def _set_state(self, lane_id, st):
        self.ctrl.set_voice_state(lane_id, st)

    def _err(self, lane_id, code, msg):
        log.error("[%s] %s: %s", lane_id, code, msg)
        self._set_state(lane_id, "error")
        if self.on_error:
            try:
                self.on_error(lane_id, code, str(msg))
            except Exception:
                pass

    def muted(self):
        return bool(self.cfg["audio"].get("mute_all"))

    def _lane_visible(self, lane_id: str) -> bool:
        lane_cfg = getattr(self.cfg, "lane", None)
        if lane_cfg is None:
            return True      # minimal test doubles have no lane UI settings
        return bool(lane_cfg(lane_id).get("visible", True))

    def epoch(self, lane_id):
        return self.ctrl.epoch(lane_id)

    def _note(self, name: str, lane: str = "", rt_id: str = "", **fields):
        """Timing is EVIDENCE, never a dependency: a failed journal write must
        not swallow the round trip it was supposed to document, and must not
        break capture.

        NOTE for the next editor: this helper must call the CONTROLLER — a
        blanket rename of `self.ctrl.note_event(` to `self._note(` once turned
        the body into a call to itself, the RecursionError was swallowed here,
        and every audio-engine timing event silently vanished (AU caught it as
        a journal that stopped growing). test_note_reaches_the_journal pins it."""
        try:
            self.ctrl.note_event(name, lane=lane, rt_id=rt_id, **fields)
        except Exception:
            log.debug("timing event %s failed", name, exc_info=True)

    def _safe_input_device(self) -> str:
        try:
            return self._input_device() or ""
        except Exception:
            return "(device lookup failed)"

    def _safe_input_state(self) -> dict:
        try:
            return dict(self.input_state or {})
        except Exception:
            return {}

    def _rt(self, what: str, lane: str) -> str:
        try:
            return (getattr(self.ctrl, what)(lane) or "") if                 hasattr(self.ctrl, what) else ""
        except Exception:
            return ""

    # -------------------------------------------------------------- devices
    def refresh_devices(self) -> dict:
        """Re-read + reclassify every input/output from real device metadata and
        run the selection policy. Safe to call from any view; returns the
        current input decision (see devices.choose_input)."""
        try:
            srcs, sinks, dsrc, dsink = pulse_lists()
            inputs = devices_mod.input_devices()
            self.devices = {
                "sources": srcs, "sinks": sinks,
                "default_source": dsrc, "default_sink": dsink,
                "inputs": inputs,
                "input_rows": [{"name": d.name, "friendly": d.friendly,
                                "kind": d.kind, "connected": d.connected,
                                "is_default": d.is_default,
                                "usable": d.usable_input} for d in inputs],
                "output_rows": devices_mod.output_devices(),
            }
        except Exception as e:
            log.debug("device refresh failed: %s", e)
        try:
            bt = devices_mod.bt_headsets()
        except Exception:
            bt = []
        self.input_state = devices_mod.choose_input(
            self.cfg["audio"].get("input_device") or "",
            self.devices.get("inputs") or [],
            self.devices.get("default_source") or "",
            bool(self.cfg["audio"].get("allow_test_input")),
            bt=bt, default_sink=self.devices.get("default_sink") or "")
        self.input_is_test = bool(self.input_state.get("test_input"))
        self._muted_sources = {d.name for d in (self.devices.get("inputs") or [])
                               if getattr(d, "muted", False)}
        return self.input_state

    def _note_device_change(self, prev: dict):
        """Card §2: recover VISIBLY from disappearance / reappearance / a
        default that was changed under us — never keep saying 'listening'."""
        if not prev:
            return
        want = self.cfg["audio"].get("input_device") or ""
        cur_inputs = {d.name: d for d in (self.devices.get("inputs") or [])}
        prev_inputs = {d.name: d for d in (prev.get("inputs") or [])}
        for name, d in cur_inputs.items():
            was = prev_inputs.get(name)
            if was is not None and not was.connected and d.connected:
                self._err(self.ctrl.last_lane_touched or "cli", "input-back",
                          f"{d.friendly} is connected again — you can pick it "
                          "in Station")
        lost = getattr(self, "_lost_input", None)
        if want and want not in cur_inputs and want in prev_inputs \
                and not (lost and lost.get("device") == want):
            owner = self.capture_owner()
            lane_id = owner[1] if owner else (self.ctrl.last_lane_touched or "cli")
            self.ctrl.invalidate_lane(lane_id, "input disappeared")
            for lid, ch in list(self._chan.items()):
                if ch.get("on"):
                    self.stop_channel(lid, flush=False)
            if self._cap is not None:
                self._teardown_capture()
            self._err(lane_id, "input-gone",
                      f"the microphone in use ({prev_inputs[want].friendly}) "
                      "disappeared — capture stopped, nothing is being recorded")
        new_state = (self.input_state or {}).get("state")
        if new_state != prev.get("state"):
            log.info("input policy: %s -> %s (%s)", prev.get("state"), new_state,
                     (self.input_state or {}).get("reason", ""))

    def _poll_devices(self):
        prev = {"inputs": self.devices.get("inputs"),
                "default_source": self.devices.get("default_source"),
                "state": (self.input_state or {}).get("state")}
        try:
            # the first poll has nothing to compare with: no "change" to report
            prev_out = self.output_truth() if self.devices.get("output_rows") else {}
        except Exception:
            prev_out = {}
        try:
            state = self.refresh_devices()
        except Exception as e:
            log.debug("device poll failed: %s", e)
            return True
        try:
            self.check_capture_gone()       # before anything else reads the old capture
        except Exception:
            log.debug("capture disconnect check failed", exc_info=True)
        try:
            self._note_output_change(prev_out, self.output_truth())
            self.resume_held_speech()
        except Exception:
            log.debug("output change handling failed", exc_info=True)
        try:
            self.check_capture_health()
        except Exception:
            log.debug("capture health check failed", exc_info=True)
        if state.get("usable"):
            # dead-input honesty: remember the physical device the operator
            # picked; if it vanished while we were listening, say so.
            want = self.cfg["audio"].get("input_device") or ""
            for lid, ch in list(self._chan.items()):
                if want and want not in self.devices["sources"] and ch.get("on"):
                    log.warning("selected input %s unplugged; stopping lane %s",
                                want, lid)
                    self.ctrl.invalidate_lane(lid, "input disappeared")
                    self.stop_channel(lid, flush=False)
                    self._err(lid, "input-gone",
                              f"selected microphone {want} disappeared")
        if prev.get("default_source") and prev["default_source"] != \
                self.devices.get("default_source") and self._cap is not None \
                and not state.get("usable"):
            lid = self._cap["owner"][1]
            self.ctrl.invalidate_lane(lid, "system input changed")
            self._err(lid, "input-changed",
                      "the system input changed to something unusable — capture "
                      "stopped so nothing wrong is recorded")
            self._teardown_capture()
        self._note_device_change(prev)
        return True

    CAPTURE_PROBLEMS = {
        "mic-no-data": "{label} stopped delivering audio — nothing is being heard. "
                       "Reconnect it, or pick another microphone in Settings",
        "mic-muted": "{label} is muted in the system — unmute it to be heard",
        "mic-silent": "{label} sends pure digital silence — it is probably muted "
                      "(hardware switch or system mute)",
    }

    def check_capture_gone(self) -> bool:
        """Card B disconnect: the device an OPEN capture records from is no
        longer in the system's source list. PipeWire would quietly move the
        stream to another source (the same reroute measured for outputs), so
        the capture is stopped — pinned or Automatic — and said; when that
        device comes back the operator is told and starts listening again."""
        cap = self._cap
        sources = (getattr(self, "devices", None) or {}).get("sources") or []
        lost = getattr(self, "_lost_input", None)
        if lost and lost.get("device") in sources:
            self._lost_input = None
            self._note("capture_device_back", lane=lost.get("lane", ""),
                       device=lost.get("device"))
            self.ctrl.note_station_line(
                lost.get("lane") or "cli",
                f"{lost.get('label') or lost.get('device')} is connected again — press 🎧 "
                "(or hold 🎙) to listen again")
        if cap is None or cap.get("waking") or not sources:
            return False
        dev = cap.get("device") or ""
        if not dev or dev in sources:
            return False
        owner = cap.get("owner") or ("", "cli")
        label = cap.get("label") or (self.input_state or {}).get("label") or dev
        self._lost_input = {"device": dev, "label": label, "lane": owner[1]}
        self._note("capture_device_gone", lane=owner[1], device=dev)
        self.ctrl.invalidate_lane(owner[1], "input disappeared")
        if owner[0] == "channel":
            self.stop_channel(owner[1], flush=False)
        else:
            self._abort_owner(owner)
        if self._cap is cap:
            self._teardown_capture()
        self._cap_problem = None
        self._err(owner[1], "input-gone",
                  f"the microphone in use ({label}) disappeared — capture stopped, nothing "
                  "is being recorded (it is never switched to another input by itself)")
        return True

    def check_capture_health(self):
        """Card B: put a REAL capture problem on the head, the banner and the
        chat at once (voice state 'error' + a readable line), and take it back
        when audio flows again. Quiet audio is never a problem."""
        if self.check_capture_gone():
            return
        cap = self._cap
        owner = cap.get("owner") if cap else None
        prev = getattr(self, "_cap_problem", None)
        problem = None
        if cap is not None:
            sig = self.input_signal()
            if sig.get("capture") == "no-data":
                problem = "mic-no-data"
            elif sig.get("muted"):
                problem = "mic-muted"
            elif sig.get("sound") == "digital-silence":
                problem = "mic-silent"
        if problem == (prev or {}).get("code") and (prev or {}).get("owner") == owner:
            return
        self._cap_problem = {"code": problem, "owner": owner} if problem else None
        if problem and owner:
            label = (self.input_state or {}).get("label") or (cap or {}).get("device") \
                or "the microphone"
            self._note("capture_problem", lane=owner[1], code=problem,
                       device=(cap or {}).get("device", ""))
            self._err(owner[1], problem, self.CAPTURE_PROBLEMS[problem].format(label=label))
        elif prev and prev.get("owner"):
            lid = prev["owner"][1]
            self._note("capture_recovered", lane=lid, code=prev.get("code"))
            if cap is not None and owner == prev["owner"]:
                self.ctrl.note_station_line(lid, "microphone OK again — audio is arriving")
                lane = self.ctrl.lanes.get(lid)
                if lane is not None and lane.voice_state == "error":
                    self._set_state(lid, "listening" if lane.channel_on else
                                    ("recording" if owner[0] == "ptt" else "idle"))

    def _note_output_change(self, prev: dict, cur: dict):
        """Card A4: a disconnect, reconnect, mute or default change of the
        output is SAID, once, where the operator reads — never discovered
        later as a silent reply."""
        if not prev or not cur:
            return
        key = lambda t: (t.get("state"), t.get("device"))
        if key(prev) == key(cur):
            return
        lid = getattr(self.ctrl, "last_lane_touched", "") or "cli"
        log.info("output: %s/%s -> %s/%s (%s)", prev.get("state"), prev.get("device"),
                 cur.get("state"), cur.get("device"), cur.get("reason", ""))
        self._note("output_changed", lane=lid, prev_state=prev.get("state"),
                   prev_device=prev.get("device"), state=cur.get("state"),
                   device=cur.get("device"), mode=cur.get("mode"))
        note = getattr(self.ctrl, "note_station_line", None)
        if note is None:
            return
        if cur.get("playable") and not prev.get("playable"):
            note(lid, f"speaker ready: {cur.get('label')}")
        elif not cur.get("playable"):
            note(lid, f"speaker problem: {cur.get('reason')}")
        elif cur.get("mode") == "auto" and prev.get("device") != cur.get("device"):
            note(lid, f"automatic speaker now follows the system default: {cur.get('label')}")

    def input_device_state(self) -> dict:
        """The Station / status truth about the microphone (never a guess)."""
        if not getattr(self, "input_state", None):
            return self.refresh_devices()
        st = dict(self.input_state)
        st["open"] = bool(self._cap)
        st["owner"] = (self._cap or {}).get("owner") if self._cap else None
        st["level"] = round(float(self.levels.get("input") or 0.0), 4)
        return st

    def _input_device(self) -> str:
        """DELIBERATELY strict (card §2): only a policy-approved device is ever
        handed to pulsesrc. A speaker monitor is never captured silently, and an
        unusable selection returns '' so `_open_capture` refuses to start rather
        than falling back to the system default (which on this host is the
        headset's playback monitor — i.e. recording the computer, not you)."""
        st = self.input_device_state() if not getattr(self, "input_state", None) \
            else self.input_state
        if not st.get("usable"):
            return ""
        dev = st.get("device") or ""
        return dev if dev in self.devices.get("sources", []) else ""

    def input_block_reason(self) -> str:
        st = self.input_device_state()
        if st.get("usable"):
            return ""
        reason = st.get("reason") or "no usable microphone is selected"
        hint = st.get("microphone_hint") or ""
        return (f"{reason}" + (f" — available: {hint}" if hint and hint not in reason else ""))

    def input_stalled(self, within: float = NO_DATA_STALL_S) -> bool:
        """True while a capture is OPEN but the device has delivered NO audio
        buffers at all for `within` seconds — a stalled or dead capture.

        It used to be true after four seconds without input above the VAD
        threshold, so a healthy microphone in a quiet room was called dead at
        every ordinary pause and recovered the moment the operator spoke
        (card B incident). Quiet PCM is 'listening, waiting for speech'; only
        missing data is a stall. A Bluetooth headset that is still switching
        to headset mode has no pipeline yet and is not stalled either."""
        cap = self._cap
        if cap is None or cap.get("waking") or cap.get("pipe") is None:
            return False
        since = max(float(getattr(self, "_last_buffer_at", 0.0) or 0.0),
                    float(getattr(self, "_last_open_at", 0.0) or 0.0))
        return (time.monotonic() - since) > within

    def input_signal(self) -> dict:
        """What the OPEN capture is doing right now, data first, voice second:

          capture  closed | waking | no-data | flowing
          sound    speech | quiet | digital-silence   (only while flowing)
          muted    the system reports the capture source as muted

        'quiet' is healthy listening. 'digital-silence' (exact zeros for
        DIGITAL_SILENCE_S) and 'muted' are warnings with a cause; 'no-data' is
        the only stall."""
        cap = self._cap
        out = {"capture": "closed", "sound": "", "muted": False,
               "data_age_s": None, "buffers": int(getattr(self, "_buffers_seen", 0))}
        if cap is None:
            return out
        dev = cap.get("device") or ""
        out["muted"] = bool(dev and dev in getattr(self, "_muted_sources", set()))
        if cap.get("waking") or cap.get("pipe") is None:
            out["capture"] = "waking"
            return out
        now = time.monotonic()
        last = float(getattr(self, "_last_buffer_at", 0.0) or 0.0)
        out["data_age_s"] = round(now - last, 3) if last else None
        if self.input_stalled():
            out["capture"] = "no-data"
            return out
        out["capture"] = "flowing"
        thr = float(self.cfg["audio"].get("vad_on_rms", RMS_THRESHOLD_DEFAULT))
        zero = float(getattr(self, "_zero_since", 0.0) or 0.0)
        if zero and now - zero >= DIGITAL_SILENCE_S:
            out["sound"] = "digital-silence"
        elif float(self.levels.get("input") or 0.0) >= thr:
            out["sound"] = "speech"
        else:
            out["sound"] = "quiet"
        return out

    def input_truth(self) -> dict:
        """Everything the Station needs to say about the microphone in one
        call — state, friendly label, test-input flag, live level, signal."""
        st = dict(self.input_device_state())
        st.update({
            "open": bool(self._cap),
            "owner": (self._cap or {}).get("owner") if self._cap else None,
            "level": round(float(self.levels.get("input") or 0.0), 4),
            "stalled": self.input_stalled(),
            "signal": self.input_signal(),
            "retained_bytes": (cap_retained_bytes(self._cap) if self._cap else 0),
            "output": self.output_truth(),
            "blocked_reason": "" if st.get("usable") else self.input_block_reason(),
            "inputs": st.get("candidates") or [r["name"] for r in
                                               self.devices.get("input_rows") or []],
            "rows": self.devices.get("input_rows") or [],
            "out_rows": self.devices.get("output_rows") or [],
            "default_source": self.devices.get("default_source", ""),
            "default_sink": self.devices.get("default_sink", ""),
        })
        return st

    def output_truth(self) -> dict:
        """The CURRENT output decision (devices.choose_output): which sink a
        reply would play on right now, and whether it can be heard there."""
        a = self.cfg["audio"]
        devs = getattr(self, "devices", None) or {}
        return devices_mod.choose_output(a.get("output_device") or "",
                                         devs.get("output_rows") or [],
                                         devs.get("default_sink") or "",
                                         a.get("output_label") or "")

    def _output_device(self) -> str:
        """The intended sink name (the pinned one even while it is missing)."""
        t = self.output_truth()
        devs = getattr(self, "devices", None) or {}
        return (t.get("device") or self.cfg["audio"].get("output_device")
                or devs.get("default_sink") or "")

    # -------------------------------------------------------------- capture
    def _open_capture(self, owner) -> bool:
        with self._cap_lock:
            if self._cap is not None:
                if self._cap["owner"] == owner:
                    return True
                log.warning("capture owner busy (%s); refusing %s",
                            self._cap["owner"], owner)
                return False
            # CARD §2 GATE: never open a pipeline on an input the policy does not
            # approve. Without this, an empty device would silently become the
            # system default — on this host the Jabra *playback monitor*.
            state = self.input_device_state()
            if state.get("usable") and state.get("bt_wake"):
                return self._wake_bt_headset(owner, state["bt_wake"])
            dev = self._input_device()
            if not state.get("usable"):
                self.input_busy_reason = self.input_block_reason()
                self._err(owner[1], "no-microphone",
                          self.input_busy_reason
                          or "no usable microphone — choose one in Station")
                return False
            self.input_busy_reason = ""
            if not dev:
                self._err(owner[1], "input-unavailable",
                          "the approved input is not present right now — "
                          "capture did not start (nothing was recorded)")
                return False
            cap = self._start_capture_pipeline(owner, dev, state)
            if cap is None:
                return False
            self._cap = cap
            return True

    def _start_capture_pipeline(self, owner, dev: str, state: dict, cap=None):
        """Open the recording pipeline on an APPROVED device; returns the cap
        dict (or None after reporting the error). Caller holds _cap_lock."""
        self._last_heard_at = 0.0
        self._last_heard_wall = 0.0
        self._last_heard_buffer_s = 0.0
        self._last_heard_rms = 0.0
        self._last_heard_threshold = 0.0
        self._last_heard_uncertainty_s = 0.0
        self._level_at = 0.0
        self._last_open_at = time.monotonic()
        cap_label = ("TEST INPUT " if state.get("test_input") else "") + dev
        log.info("opening capture on %s (owner=%s)", cap_label, owner)
        desc = (f'pulsesrc name=src device="{dev}" '
                "! audioconvert ! audioresample "
                f"! audio/x-raw,format=S16LE,rate={SAMPLE_RATE},channels={CHANNELS} "
                "! appsink name=sink emit-signals=true max-buffers=200 "
                  "drop=false sync=false")
        try:
            pipe = Gst.parse_launch(desc)
        except Exception as e:
            self._err(owner[1], "mic-open-failed", e)
            return None
        try:
            pipe.get_child_by_name("src").set_property("do-echo-cancellation", True)
        except Exception:
            pass
        if dev.startswith("bluez_input."):
            # keeps WirePlumber's headset profile while we record (the role
            # a browser call carries); USB/jack mics never set it, so a
            # Bluetooth speaker used only for output is never switched
            _set_communication_role(pipe.get_child_by_name("src"))
        if cap is None:
            cap = {"samples": [], "owner": owner, "start_t": time.monotonic()}
        cap["pipe"] = pipe
        cap["device"] = dev
        cap["label"] = (state.get("label") or (self.input_state or {}).get("label") or dev)
        cap.setdefault("lock", threading.Lock())
        cap.setdefault("base", 0)
        cap.setdefault("bytes", 0)
        self._last_buffer_at = 0.0
        self._buffers_seen = 0
        self._zero_since = 0.0
        sink = pipe.get_child_by_name("sink")

        def on_sample(bs):
            if self._cap is not cap:
                return Gst.FlowReturn.OK
            smp = bs.emit("pull-sample")
            if smp is None:
                return Gst.FlowReturn.OK
            buf = smp.get_buffer()
            ok, mapd = buf.map(Gst.MapFlags.READ)
            if ok:
                data = bytes(mapd.data)
                self._ingest_buffer(cap, data)
                now = time.monotonic()
                if now - self._level_at > 0.08:
                    self._level_at = now
                    rms = rms_i16(data)
                    self.levels["input"] = rms
                    threshold = float(self.cfg["audio"].get(
                        "vad_on_rms", RMS_THRESHOLD_DEFAULT))
                    if rms >= threshold:
                        buffer_s = len(data) / (2.0 * SAMPLE_RATE)
                        self._last_heard_at = now   # the device is ALIVE
                        self._last_heard_wall = time.time()
                        self._last_heard_buffer_s = buffer_s
                        self._last_heard_rms = rms
                        self._last_heard_threshold = threshold
                        # Level is evaluated at most every 80 ms, over a
                        # whole captured PCM buffer. Retain that sampling
                        # interval and buffer span as timing uncertainty.
                        self._last_heard_uncertainty_s = 0.08 + buffer_s
                buf.unmap(mapd)
            return Gst.FlowReturn.OK

        sink.connect("new-sample", on_sample)
        bus = pipe.get_bus()
        bus.add_signal_watch()

        def on_msg(b, msg):
            if self._cap is not cap:
                return
            if msg.type == Gst.MessageType.ERROR:
                gerr = msg.parse_error()[1]
                self._err(owner[1], "mic-lost", gerr)
                if owner[0] == "channel":
                    cur = self._chan.pop(owner[1], None)
                    if cur and cur.get("tick"):
                        try:
                            GLib.source_remove(cur["tick"])
                        except Exception:
                            pass
                    self.ctrl.lanes[owner[1]].channel_on = False
                self._teardown_capture()
        bus.connect("message::error", on_msg)
        change_res = pipe.set_state(Gst.State.PLAYING)
        if change_res == Gst.StateChangeReturn.FAILURE:
            pipe.set_state(Gst.State.NULL)
            self._err(owner[1], "mic-denied",
                      "microphone could not open (busy or denied)")
            return None
        # live sources report NO_PREROLL until first data — that is OPEN,
        # not failed. Only a sustained NULL/FAILURE state below is fatal.
        final = pipe.get_state(1.0)[1]
        if final == Gst.State.NULL:
            pipe.set_state(Gst.State.NULL)
            self._err(owner[1], "mic-denied",
                      "microphone could not start (busy or denied)")
            return None
        return cap

    # Bluetooth headset in a playback-only profile: wake its microphone the way
    # a browser call does, and record ONLY once the headset mic exists.
    BT_WAKE_TIMEOUT_S = 6.0

    def _wake_bt_headset(self, owner, h: dict) -> bool:
        """Caller holds _cap_lock. A throw-away input stream with the
        Communication role makes WirePlumber switch the default-sink headset to
        its headset profile. Its audio goes to a fakesink — never into a
        recording (until the switch it would be the speaker monitor). The real
        capture opens on the headset's own bluez_input source as soon as it
        appears; nothing is recorded before that."""
        try:
            wake = Gst.parse_launch("pulsesrc name=src ! fakesink sync=false")
            _set_communication_role(wake.get_child_by_name("src"))
            if wake.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("wake stream refused")
        except Exception as e:
            self._err(owner[1], "mic-open-failed",
                      f"could not wake {h.get('description')}'s microphone: {e}")
            return False
        log.info("waking %s microphone (headset mode) for %s", h.get("description"), owner)
        cap = {"pipe": None, "wake": wake, "samples": [], "owner": owner,
               "start_t": time.monotonic(), "waking": h}
        self._cap = cap
        self._last_open_at = time.monotonic()
        self.ctrl.note_station_line(
            owner[1], f"turning on {h.get('description')}'s microphone: headset mode "
                      "while you talk (lower playback quality), high quality returns "
                      "about 2 s after…")
        prefix = f"bluez_input.{h['addr']}"
        t0 = time.monotonic()

        def poll():
            if self._cap is not cap:
                _release_pipe(wake)
                return False
            srcs = [ln.split("\t")[1] for ln in _pactl_short("sources")
                    if len(ln.split("\t")) > 1]
            dev = next((n for n in srcs if n.startswith(prefix)), "")
            if not dev:
                if time.monotonic() - t0 > self.BT_WAKE_TIMEOUT_S:
                    self._err(owner[1], "no-microphone",
                              f"{h.get('description')} did not switch to headset mode "
                              "— nothing was recorded; try again, or pick another "
                              "microphone in Settings")
                    self._abort_owner(owner)
                    return False
                return True
            with self._cap_lock:
                if self._cap is not cap:
                    _release_pipe(wake)
                    return False
                started = self._start_capture_pipeline(owner, dev, {}, cap=cap)
            _release_pipe(wake)
            cap.pop("wake", None)
            cap.pop("waking", None)
            if started is None:
                self._abort_owner(owner)
                return False
            log.info("%s microphone is on (%s)", h.get("description"), dev)
            self.refresh_devices()
            return False
        GLib.timeout_add(150, poll)
        return True

    def _abort_owner(self, owner):
        """End a capture that never really started (wake failed/timed out)."""
        if owner[0] == "channel":
            self.stop_channel(owner[1], flush=False)
        else:
            self._teardown_capture()
            if self._ptt_lane == owner[1]:
                self._ptt_lane = None
                self._ptt_started = 0.0
            self._set_state(owner[1], "idle")

    def _teardown_capture(self):
        """Detach the pipeline synchronously (so nothing can read it again) but
        NEVER block the GTK main loop on the GStreamer state change: a
        `set_state(NULL)` on a live pulsesrc can stall (PipeWire under load),
        and a stalled main loop means the microphone stays open AND SIGTERM is
        ignored — the stuck-recording failure the card forbids. The change runs
        on a worker with a deadline; if it does not finish, the process-exit
        path (app.force_exit) still tears the client down, which releases the
        capture at the sound server."""
        with self._cap_lock:
            cap, self._cap = self._cap, None
        if not cap:
            return cap
        if cap.get("wake") is not None:
            _release_pipe(cap.pop("wake"))
        pipe = cap.get("pipe")
        if pipe is None:
            return cap

        def release():
            # send_state() is NON-blocking (unlike set_state) — a blocking
            # GStreamer call on this thread can hold the GIL and starve the GTK
            # main loop, which is how a SIGTERM ended up needing the 6 s
            # force-exit watchdog with a channel open (AU round #4).
            try:
                pipe.send_state(Gst.State.NULL)
                cap["released"] = True
            except Exception:
                try:
                    pipe.set_state(Gst.State.NULL)
                    cap["released"] = True
                except Exception:
                    pass
        t = threading.Thread(target=release, daemon=True, name="cap-release")
        cap["release_thread"] = t
        t.start()
        return cap

    def capture_owner(self):
        return self._cap["owner"] if self._cap else None

    # ------------------------------------------------- bounded retention (F)
    def _ingest_buffer(self, cap, data: bytes):
        """One captured buffer (streaming thread): record that DATA arrived
        (card B, independent of loudness), then append and trim so only the
        owned window is retained (card F)."""
        now = time.monotonic()
        self._last_buffer_at = now
        self._buffers_seen = int(getattr(self, "_buffers_seen", 0)) + 1
        if is_digital_silence(data):
            if not getattr(self, "_zero_since", 0.0):
                self._zero_since = now
        else:
            self._zero_since = 0.0
        with _cap_lock(cap):
            cap["samples"].append(data)
            cap["bytes"] = int(cap.get("bytes", 0)) + len(data)
        cap_trim(cap, self._capture_keep_from(cap))
        held = cap_retained_bytes(cap)
        if held > getattr(self, "retained_peak", 0):
            self.retained_peak = held

    def _max_utterance_s(self) -> float:
        """The operator's longest single message (Settings), clamped to what was measured."""
        try:
            v = float(self.cfg["audio"].get("max_utterance_s") or MAX_UTTERANCE_S)
        except (TypeError, ValueError, KeyError, AttributeError):
            v = MAX_UTTERANCE_S
        lo, hi = MAX_UTTERANCE_RANGE_S
        return min(hi, max(lo, v))

    def _capture_keep_from(self, cap) -> int:
        """Oldest absolute buffer index anything still owns.

        Owners: the pre-roll (always), the channel segment being recorded
        (from its start, which already includes its pre-roll), and a
        push-to-talk window (its own capture, or the borrowed channel tail).
        Anything older has been sent or was never speech. A pathological
        utterance is cut at 1.25 x MAX_UTTERANCE_S even if the main loop is
        late finalizing it, so retention has a hard ceiling."""
        keep = cap_preroll_start(cap)
        owner = cap.get("owner") or ("", "")
        if owner[0] == "ptt":
            keep = min(keep, int(cap.get("ptt_from", cap.get("base", 0))))
        elif owner[0] == "channel":
            ch = (getattr(self, "_chan", {}) or {}).get(owner[1]) or {}
            if ch.get("recording"):
                keep = min(keep, int(ch.get("consumed", keep)))
            if cap.get("ptt_from") is not None and getattr(self, "_ptt_lane", None) == owner[1]:
                keep = min(keep, int(cap["ptt_from"]))
        longest = self._max_utterance_s()
        ceiling = int(longest * 1.25 * BYTES_PER_S)
        if cap_retained_bytes(cap) > ceiling:
            # keep the newest `ceiling` bytes whatever the owners say
            keep = max(keep, cap_preroll_start(cap, longest * 1.25))
        return keep

    def cancel_lane_capture(self, lane_id: str, reason: str = "") -> bool:
        """Cancel this lane's live capture without routing old audio forward.

        A pane/session change must not rebind audio that began under the old
        identity to the newly selected destination. Never tears down the other
        lane's capture owner.
        """
        owner = self.capture_owner()
        if owner is None or owner[1] != lane_id:
            return False
        rid = self.ctrl.current_rt(lane_id) or ""
        self._note("capture_cancelled", lane=lane_id, rt_id=rid,
                   owner=owner[0], reason=reason or "cancelled")
        if owner[0] == "channel":
            self.stop_channel(lane_id, flush=False)
        else:
            self._teardown_capture()
            self._ptt_started = 0.0
            self._ptt_lane = None
            self._set_state(lane_id, "idle")
        if self._ptt_lane == lane_id:
            self._ptt_lane = None
            self._ptt_started = 0.0
        if "unavailable" in (reason or "").lower():
            msg = ("voice capture cancelled because the selected session is "
                   "unavailable; the captured audio was discarded")
        elif "session" in (reason or "").lower() or "pane" in (reason or "").lower():
            msg = ("voice capture cancelled because the selected session changed; "
                   "the captured audio was discarded")
        else:
            msg = (f"voice capture cancelled ({reason or 'cancelled'}); "
                   "the captured audio was discarded")
        self.ctrl.note_station_line(lane_id, msg)
        return True

    def segment_active(self, lane_id: str) -> bool:
        """True only while the USER's voice is actively being captured (a PTT
        hold or an in-progress channel segment). An armed-but-silent hands-free
        channel must NOT hold replies back forever — the browser gates speech
        on recording, not on the channel being open (app.js micOn)."""
        own = self.capture_owner()
        if own and own[0] == "ptt" and own[1] == lane_id:
            return True
        ch = self._chan.get(lane_id)
        return bool(ch and ch.get("recording"))

    # ---------------------------------------------------------- push-to-talk
    def ptt_down(self, lane_id: str, origin: str = "button"):
        """origin: "button" (pointer holds Button1 — a lost-release watchdog on
        the physical button is correct) | "key" (global hotkey holds a KEYBOARD
        key; the pointer button is irrelevant and the keyboard-release poller in
        HotkeyManager owns the end — arming the pointer watchdog here would end
        the hold in ~120 ms, the AU rework-#1 regression)."""
        if not self._lane_visible(lane_id):
            self.ctrl.set_status(lane_id, "push-to-talk refused — this head is hidden")
            self._set_state(lane_id, "idle")
            return
        if self.muted():
            self._set_state(lane_id, "muted")
            return
        own = self.capture_owner()
        if own and own[0] == "channel" and own[1] != lane_id:
            # One coherent capture owner across LANES too: an open hands-free
            # channel on the other head keeps its mic; a PTT on THIS head must
            # not steal or share it (that split one utterance across lanes).
            self._err(lane_id, "channel-busy",
                      f"voice channel is open on the other head ({own[1]}) — "
                      "close it before push-to-talk here (no lane switch mid-utterance)")
            return
        if own and own[0] == "channel" and own[1] == lane_id:
            # same lane: PTT borrows the channel's ONE pipeline (browser parity)
            self._ptt_started = time.monotonic()
            self._ptt_lane = lane_id
            # the borrowed window starts here (plus pre-roll) and is OWNED, so
            # retention trimming cannot drop it while the key is held (card F)
            self._cap["ptt_from"] = cap_preroll_start(self._cap)
            self.ctrl.invalidate_lane(lane_id, "ptt barge-in")
            self.cancel_speak(lane_id, "ptt barge-in")
            self._set_state(lane_id, "recording")
            self._note(timing.PTT_DOWN, lane=lane_id, origin=origin,
                       borrowed_channel=True, device=self._safe_input_device(),
                       test_input=bool(getattr(self, "input_is_test", False)))
            log.info("[%s] PTT borrows the open channel's ONE pipeline "
                     "(no second microphone, no lane switch)", lane_id)
            return
        if not self._open_capture(("ptt", lane_id)):
            return
        self._ptt_started = time.monotonic()
        self._ptt_lane = lane_id
        self.ctrl.invalidate_lane(lane_id, "ptt barge-in")
        self.cancel_speak(lane_id, "ptt barge-in")
        self._set_state(lane_id, "recording")
        rid = self._rt("open_round_trip", lane_id)
        self._note(timing.PTT_DOWN, lane=lane_id, rt_id=rid, origin=origin,
                   device=self._safe_input_device(),
                   test_input=bool(getattr(self, "input_is_test", False)),
                   input_state=self._safe_input_state().get("state", ""),
                   silence_ms=int(self._pref("silence_ms")))
        if origin == "button":
            self._arm_release_watch("ptt", lane_id)

    def _arm_release_watch(self, kind: str, lane_id: str):
        """Lost-release recovery for the BUTTON path (card B): poll the real
        pointer button state (core query, never event content) while held; if
        the physical Button1 is no longer down — e.g. the release landed on the
        other head, a WM grab ate it, the app switched mid-hold — end the hold
        exactly once. Hard cap: the operator's longest single message (it was a
        fixed 20 s, which cut a long held message off — 2026-10-25)."""
        if kind != "ptt":
            return
        try:
            root = self._watch_dpy.screen().root
        except Exception:
            from Xlib import display as xd
            self._watch_dpy = xd.Display()
            root = self._watch_dpy.screen().root
        t0 = time.monotonic()
        limit = self._max_utterance_s()

        def tick():
            own = self.capture_owner()
            if not own or own != ("ptt", lane_id):
                return False          # ended by normal release
            try:
                state = root.query_pointer()
                held = bool(state.mask & 1 << 8)   # Button1Mask
            except Exception:
                held = True            # X query hiccup: do NOT kill a live hold
            if not held or time.monotonic() - t0 > limit:
                log.info("[%s] release-watch ended hold (%s)", lane_id,
                         "button-up" if not held else f"{int(limit)} s cap")
                if held:
                    self.ctrl.note_station_line(
                        lane_id, f"hold-to-talk passed {_span_label(limit)}, so it was sent "
                                 "as it is (Settings → Longest single message)")
                self.ptt_up(lane_id)
                return False
            return True
        GLib.timeout_add(120, tick)

    def ptt_up(self, lane_id: str):
        own = self.capture_owner()
        ptt_lane = getattr(self, "_ptt_lane", None)
        if own and own[1] != lane_id:
            # Any other lane's capture (PTT or hands-free) owns the microphone.
            # A refused PTT-down on this lane must not turn its release into a
            # borrowed-channel transmit or emit a misleading timing event.
            if ptt_lane == lane_id:
                self._ptt_lane = None
                self._ptt_started = 0.0
            else:
                state = self.ctrl.lanes[lane_id]
                if state.voice_state in ("recording", "error") and not state.channel_on:
                    self._set_state(lane_id, "idle")
            return
        if ptt_lane != lane_id:
            # A release after a failed open only clears the transient visual
            # state. Channel ownership alone does not imply an accepted PTT down.
            if own is None:
                state = self.ctrl.lanes[lane_id]
                if state.voice_state in ("recording", "error") and not state.channel_on:
                    self._set_state(lane_id, "idle")
            return
        if own is None:
            # Failed-open and lost-input errors are recorded in Station's
            # transcript/status. Releasing the physical control clears only
            # the transient button state; it never claims a capture existed.
            self._ptt_lane = None
            self._ptt_started = 0.0
            if self.ctrl.lanes[lane_id].voice_state in ("recording", "error") \
                    and not self.ctrl.lanes[lane_id].channel_on:
                self._set_state(lane_id, "idle")
            return
        if own[0] not in ("ptt", "channel"):
            self._ptt_lane = None
            self._ptt_started = 0.0
            return
        release_mono = time.monotonic()
        release_wall = time.time()
        hold_started = self._ptt_started
        dur = release_mono - hold_started
        cap = self._cap
        if cap is not None and own[0] == "channel":
            # the borrowed tail: from this hold's own start, never the whole
            # channel history (which is no longer retained anyway)
            start = cap.get("ptt_from")
            if start is None:
                start = cap_preroll_start(cap, max(0.0, release_mono - hold_started))
            clip_pcm = cap_slice(cap, start)
            cap.pop("ptt_from", None)
        elif cap is not None:
            clip_pcm = cap_slice(cap, cap.get("ptt_from", cap.get("base", 0)))
        else:
            clip_pcm = b""
        nbytes = len(clip_pcm)
        self._ptt_lane = None
        self._ptt_started = 0.0
        # Estimate speech end from the latest input buffer that crossed the
        # configured RMS threshold during this accepted hold. Silent holds have
        # no measured speech endpoint. The bound covers the 80 ms level-sample
        # cadence plus one whole PCM buffer; release remains a separate control
        # endpoint below.
        heard_mono = float(getattr(self, "_last_heard_at", 0.0) or 0.0)
        if hold_started > 0.0 and hold_started <= heard_mono <= release_mono:
            uncertainty = float(getattr(self, "_last_heard_uncertainty_s", 0.0)
                                or (0.08 + float(getattr(
                                    self, "_last_heard_buffer_s", 0.0) or 0.0)))
            gap = max(0.0, release_mono - heard_mono)
            callback_wall = float(getattr(self, "_last_heard_wall", 0.0) or 0.0)
            wall_offset = release_wall - release_mono
            heard_wall = heard_mono + wall_offset
            threshold = float(getattr(self, "_last_heard_threshold", 0.0)
                              or self.cfg["audio"].get(
                                  "vad_on_rms", RMS_THRESHOLD_DEFAULT))
            self._note(
                timing.SPEECH_ACTUAL_END, lane=lane_id,
                wall=round(heard_wall, 6), mono=round(heard_mono, 6),
                wall_pairing_method="release wall/mono offset applied to capture mono",
                wall_offset_s=round(wall_offset, 6),
                capture_callback_wall=(round(callback_wall, 6)
                                       if callback_wall > 0.0 else None),
                estimator="last above-threshold RMS capture buffer callback",
                buffer_rms=float(getattr(self, "_last_heard_rms", 0.0) or 0.0),
                threshold_rms=threshold,
                buffer_duration_s=round(float(getattr(
                    self, "_last_heard_buffer_s", 0.0) or 0.0), 6),
                sample_interval_s=0.08,
                uncertainty_s=round(uncertainty, 6),
                uncertainty_basis="80ms level sampling interval + one PCM buffer",
                release_wall=round(release_wall, 6),
                release_mono=round(release_mono, 6),
                gap_to_release_s=round(gap, 6),
                gap_to_release_uncertainty_s=round(uncertainty, 6))
        # PTT_RELEASE is a CONTROL event (the operator let go); it is not when
        # the speech ended, so the two are recorded separately (SU item 2 tail).
        self._note(timing.PTT_RELEASE, lane=lane_id,
                   wall=round(release_wall, 6), mono=round(release_mono, 6),
                   hold_s=round(dur, 3))
        self._note(timing.SPEECH_END, lane=lane_id, how="ptt-release",
                   wall=round(release_wall, 6), mono=round(release_mono, 6),
                   hold_s=round(dur, 3), captured_bytes=nbytes,
                   speech_ended_from="control-release",
                   captured_audio_s=round(nbytes / 2.0 / SAMPLE_RATE, 3))
        if own[0] == "channel":
            # the channel keeps ownership; PTT just borrows the tail window.
            # (The VAD segmenter will also finalize this clip on its silence
            # deadline; the epoch/identity + hash-settle gates make a duplicate
            # route harmless, matching the browser's channel+PTT co-existence.)
            self._set_state(lane_id, "listening" if self.ctrl.lanes[lane_id].channel_on else "idle")
            if dur >= 0.15 and clip_pcm:
                self._transmit(lane_id, clip_pcm)
            return
        self._teardown_capture()
        if dur < 0.15 or not clip_pcm:
            log.info("[%s] PTT released — clip too short, nothing sent", lane_id)
            self._set_state(lane_id, "idle")
            return
        self._transmit(lane_id, clip_pcm)

    # ----------------------------------------------------------------- STT
    def _stt_request(self, pcm: bytes) -> dict:
        """One blocking /transcribe call (worker threads only)."""
        sidecar = self.cfg["sidecar_base"].rstrip("/")
        extra = {}
        stt_engine = self._pref("stt_engine")
        if stt_engine:
            extra["engine"] = stt_engine
        body, ctype = _multipart("audio", "clip.wav", pcm_to_wav(pcm), extra or None)
        req = Request(sidecar + "/transcribe", data=body,
                      headers={"Content-Type": ctype}, method="POST")
        with urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())

    def _transmit(self, lane_id: str, pcm: bytes, rt_id: str = "", pre_stt: dict | None = None):
        """Transcribe a finished clip and route its text. `pre_stt` is a
        transcript already made in the background for exactly this audio (the
        early end of turn, card E): it is used as is, never transcribed twice."""
        if self.muted():
            self._set_state(lane_id, "muted")
            return
        if len(pcm) < SAMPLE_RATE * 2 * 0.05:
            lane = self.ctrl.lanes[lane_id]
            self._set_state(lane_id, "listening" if lane.channel_on else "idle")
            self._note(timing.CLIP_CAPTURED, lane=lane_id,
                                 rt_id=rt_id or "", dropped="clip-too-short",
                                 bytes=len(pcm))
            return
        epoch = self.epoch(lane_id)
        clip_tag = self.ctrl.capture_clip_tag(lane_id)
        ctx = (getattr(self, "_clip_ctx", {}) or {}).pop(lane_id, None)
        if ctx:
            clip_tag.update(ctx)
        rt_id = rt_id or self.ctrl.current_rt(lane_id) or self.ctrl.open_round_trip(lane_id)
        clip_tag["rt_id"] = rt_id
        truth = self.input_state or {}
        self._note(timing.CLIP_CAPTURED, lane=lane_id, rt_id=rt_id,
                             bytes=len(pcm),
                             audio_s=round(len(pcm) / 2.0 / SAMPLE_RATE, 3),
                             device=truth.get("device", ""),
                             device_label=truth.get("label", ""),
                             test_input=bool(truth.get("test_input")),
                             input_state=truth.get("state", ""))
        self._set_state(lane_id, "transcribing")

        def work():
            try:
                if pre_stt is not None:
                    d = dict(pre_stt.get("result") or {})
                    self._note(timing.STT_START, lane=lane_id, rt_id=rt_id,
                               speculative=True, wall=pre_stt.get("start_wall"))
                    self._note(timing.STT_DONE, lane=lane_id, rt_id=rt_id, speculative=True,
                               local_ms=pre_stt.get("ms"), engine=d.get("engine") or "",
                               model=d.get("model") or "", ok=bool(d.get("ok")),
                               chars=len(d.get("text") or ""),
                               note="made in the background during the pause; this "
                                    "clip was not transcribed again")
                else:
                    self._note(timing.STT_START, lane=lane_id, rt_id=rt_id)
                    t0 = time.monotonic()
                    d = self._stt_request(pcm)
                    self._note(timing.STT_DONE, lane=lane_id, rt_id=rt_id,
                               local_ms=int((time.monotonic() - t0) * 1000),
                               server_ms=d.get("ms") or d.get("elapsed_ms") or None,
                               engine=d.get("engine") or "",
                               model=d.get("model") or "",
                               ok=bool(d.get("ok")),
                               chars=len(d.get("text") or ""))
                if self.epoch(lane_id) != epoch:
                    log.info("[%s] stale transcript dropped", lane_id)
                    return
                if d.get("ok") and (d.get("text") or "").strip():
                    # straight to the main loop: the old fixed 150 ms settle here
                    # only delayed every turn (card E)
                    GLib.idle_add(lambda: self._route(
                        lane_id, d["text"].strip(), d, clip_tag, epoch))
                    return
                if d.get("ok"):
                    pass   # silence: fall through to re-arm below
                else:
                    self._err(lane_id, "stt-failed", d.get("error", "no transcript"))
                    return
            except Exception as e:
                if self.epoch(lane_id) == epoch:
                    self._err(lane_id, "stt-failed", e)
                return
            finally:
                if self.epoch(lane_id) == epoch and \
                        self.ctrl.voice_state_now(lane_id) == "transcribing":
                    lane = self.ctrl.lanes[lane_id]
                    self._set_state(lane_id, "listening" if lane.channel_on else "idle")
        threading.Thread(target=work, daemon=True, name=f"stt-{lane_id}").start()

    def _route(self, lane_id, text, meta, clip_tag, epoch):
        if self.epoch(lane_id) != epoch:
            return False
        if self.on_transcript:
            try:
                self.on_transcript(lane_id, text, meta, clip_tag)
            except Exception:
                log.exception("transcript route failed")
        return False

    # -------------------------------------------------------- channel mode
    def toggle_channel(self, lane_id: str):
        if self.ctrl.lanes[lane_id].channel_on:
            self.stop_channel(lane_id)
        else:
            self.start_channel(lane_id)

    def start_channel(self, lane_id: str):
        if not self._lane_visible(lane_id):
            self.ctrl.lanes[lane_id].channel_on = False
            self.ctrl.set_status(lane_id, "voice channel refused — this head is hidden")
            self._set_state(lane_id, "idle")
            return
        if self.muted():
            self._set_state(lane_id, "muted")
            return
        lane = self.ctrl.lanes[lane_id]
        if lane.channel_on:
            return
        own = self.capture_owner()
        if own and own[0] == "ptt" and own[1] != lane_id:
            self._err(lane_id, "ptt-busy",
                      "push-to-talk is held on the other head — the channel "
                      "did not open there (one capture owner)")
            return
        if not self._open_capture(("channel", lane_id)):
            return
        lane.channel_on = True
        self._chan[lane_id] = {"on": True, "saw_speech": False,
                               "last_loud": 0.0, "recording": False,
                               "consumed": cap_end(self._cap) if self._cap else 0,
                               "barge_ticks": 0}
        self._set_state(lane_id, "listening")

        def vad_tick():
            cur = self._chan.get(lane_id)
            if not cur or not cur.get("on") or self._cap is None \
                    or self._cap["owner"] != ("channel", lane_id):
                return bool(cur and cur.get("on"))
            self._vad_step(lane_id, cur, time.monotonic())
            return True

        self._chan[lane_id]["tick"] = GLib.timeout_add(80, vad_tick)
        log.info("[%s] channel ON", lane_id)

    def _vad_step(self, lane_id: str, cur: dict, now: float):
        """One 80 ms VAD tick of an open hands-free channel (main loop).

        While this lane's head is talking — and for ECHO_TAIL_S after — the
        raw level is not trusted: the operator's voice must pass the barge-in
        gate (card D). A passing utterance cancels the speech at once and is
        recorded from its pre-roll, so a short spoken "stop" works."""
        cap = self._cap
        lane = self.ctrl.lanes[lane_id]
        thr = float(self.cfg["audio"].get("vad_on_rms", RMS_THRESHOLD_DEFAULT))
        raw = float(self.levels.get("input") or 0.0)
        talking = lane.phase() == "talking"
        echo_live = talking or (now - float(getattr(self, "_out_last_at", 0.0) or 0.0)
                                < ECHO_TAIL_S)
        lvl = raw
        barged = False
        if echo_live and not cur.get("recording"):
            lvl, barged = self._barge_gate(lane_id, cur, raw, thr, now)
        if lvl >= thr:
            cur["last_loud"] = now
            if cur.get("spec") is not None:
                cur["spec"] = None          # they kept talking: the guess is void
            if not cur["saw_speech"]:
                cur["saw_speech"] = True
                cur["recording"] = True
                cur["segment_started"] = now
                # a fresh utterance is a fresh round trip
                self.ctrl.open_round_trip(lane_id)
                self._note(
                    timing.VAD_SPEECH_START, lane=lane_id, rms=round(lvl, 4),
                    threshold=thr, device=(self.input_state or {}).get("device", ""),
                    test_input=bool(self.input_is_test), barge_in=barged)
                # pre-roll: the segment starts PREROLL_S before detection (a
                # barge-in also keeps the ticks the gate spent deciding)
                extra = BARGE_TICKS * 0.08 if barged else 0.0
                cur["consumed"] = cap_preroll_start(cap, PREROLL_S + extra)
                cur["during_speech"] = bool(echo_live)
                if barged:
                    self._barge_in(lane_id, raw)
        elif cur["saw_speech"] and cur["recording"]:
            sil = float(self._pref("silence_ms"))
            quiet = now - cur["last_loud"]
            if self._early_end_step(lane_id, cur, now, quiet, sil, thr):
                return
            if quiet * 1000.0 >= sil:
                # the full pause passed: the WHOLE clip is transcribed (soft words
                # under the threshold after the early guess are not lost)
                self._close_segment(lane_id, cur, now, "vad-silence-deadline", thr, sil)
                return
        longest = self._max_utterance_s()
        if cur.get("recording") and now - float(cur.get("segment_started") or now) \
                >= longest:
            # card F: a pathological utterance is bounded — sent as it is, and
            # the channel keeps listening for the next one
            self.ctrl.note_station_line(
                lane_id, f"that message passed {_span_label(longest)}, so it was sent "
                         "as it is; the channel keeps listening (Settings → Longest "
                         "single message)")
            self._close_segment(lane_id, cur, now, "max-utterance", thr,
                                float(self._pref("silence_ms")))

    # ---- early end of turn (card E): a transcript is made in the background
    # after EARLY_STT_SILENCE_S of quiet. If it ends a sentence, the turn is sent
    # NOW instead of after the whole configured pause; a mid-sentence pause (no
    # final punctuation) still waits the full pause, and any new speech voids it.
    # 1.6 s, not 0.6 (2026-10-25): parakeet ends almost every fragment with a full
    # stop, so a natural 0.6 s breath split one thought into several sends.
    EARLY_STT_SILENCE_S = 1.6
    _SENTENCE_END = re.compile(r"[.!?…]+[\"'”’)\]]*$")

    def _early_end_on(self) -> bool:
        return bool(self.cfg["audio"].get("early_end", True))

    def _early_end_step(self, lane_id, cur, now, quiet, sil, thr) -> bool:
        """True when the segment was closed early (sentence complete)."""
        if not self._early_end_on() or self._cap is None:
            return False
        spec = cur.get("spec")
        if spec is None:
            if self.EARLY_STT_SILENCE_S <= quiet and quiet * 1000.0 < sil:
                self._start_spec(lane_id, cur, now)
            return False
        res = spec.get("result")
        if not res or not res.get("ok"):
            return False
        text = str(res.get("text") or "").strip()
        if text and self._SENTENCE_END.search(text) and quiet * 1000.0 < sil:
            self._close_segment(lane_id, cur, now, "sentence-complete", thr, sil, spec=spec)
            return True
        return False

    def _start_spec(self, lane_id, cur, now):
        cap = self._cap
        spec = {"t": now, "from": int(cur["consumed"]), "to": cap_end(cap),
                "start_wall": time.time(), "result": None}
        spec["pcm"] = cap_slice(cap, spec["from"], spec["to"])
        cur["spec"] = spec
        if len(spec["pcm"]) < SAMPLE_RATE * 2 * 0.05:
            spec["result"] = {"ok": False}
            return

        def work():
            t0 = time.monotonic()
            try:
                res = self._stt_request(spec["pcm"])
            except Exception as e:
                res = {"ok": False, "error": str(e)}
            spec["ms"] = int((time.monotonic() - t0) * 1000)
            spec["result"] = res
        threading.Thread(target=work, daemon=True, name=f"stt-early-{lane_id}").start()

    def _close_segment(self, lane_id, cur, now, how, thr, sil, spec=None):
        cap = self._cap
        cur["recording"] = False
        if spec is not None:
            # exactly the audio that was transcribed; what came after was quiet
            clip = spec.get("pcm") or b""
        else:
            clip = cap_slice(cap, cur["consumed"]) if cap is not None else b""
        cur["consumed"] = cap_end(cap) if cap is not None else 0
        cur["spec"] = None
        cur["saw_speech"] = False
        last_loud_wall = time.time() - (now - cur["last_loud"])
        sil_wait = round(now - cur["last_loud"], 3)
        self._note(timing.SPEECH_ACTUAL_END, lane=lane_id,
                   wall=round(last_loud_wall, 4), threshold=thr,
                   note="last sample over the VAD threshold")
        if how == "vad-silence-deadline":
            self._note(timing.VAD_DEADLINE, lane=lane_id,
                       silence_ms=sil, silence_wait_s=sil_wait)
        self._note(timing.SPEECH_END, lane=lane_id, how=how,
                   silence_ms=sil, threshold=thr,
                   speech_ended_from=("vad-deadline" if how == "vad-silence-deadline"
                                      else how),
                   silence_wait_s=sil_wait,
                   audio_s=round(len(clip) / 2.0 / SAMPLE_RATE, 3))
        # echo context travels with the clip so VoiceFlow can drop a
        # transcript of the head's own voice (card D, text-level guard)
        self._clip_ctx[lane_id] = {"during_speech": bool(cur.pop("during_speech", False)),
                                   "segment_started": cur.pop("segment_started", None)}
        if spec is not None and (spec.get("result") or {}).get("ok"):
            self._transmit(lane_id, clip, pre_stt=spec)
        else:
            self._transmit(lane_id, clip)

    def _recent_output_level(self, now: float, window: float = ECHO_WINDOW_S) -> float:
        lv = [r for t, r in list(getattr(self, "_out_levels", []) or []) if now - t <= window]
        return max(lv) if lv else 0.0

    def _barge_gate(self, lane_id, cur, raw, thr, now):
        """(level to use, barge-in?) while our own speech may be in the mic.

        coupling = learned mic-level / output-level ratio for this output
        device (how much of the head's voice reaches the microphone): it
        starts at 1.0 (assume full echo — a speaker next to the mic), falls
        fast and rises slowly while no barge-in happens. The operator must
        beat both the raised floor and coupling x output x margin for
        BARGE_TICKS consecutive ticks. Echo alone never passes; a headset
        (coupling near 0) lets a normal voice through within ~240 ms."""
        dev = self._output_device() if hasattr(self, "devices") else ""
        coupling = float(self._echo_coupling.get(dev, 1.0))
        out = self._recent_output_level(now)
        need = max(thr * BARGE_MIN_FACTOR, coupling * out * BARGE_ECHO_MARGIN)
        if raw >= need and raw > 0.0:
            cur["barge_ticks"] = int(cur.get("barge_ticks", 0)) + 1
        else:
            cur["barge_ticks"] = 0
            if out > 0.01:
                ratio = min(1.5, raw / out)
                w = 0.25 if ratio < coupling else 0.05
                self._echo_coupling[dev] = max(0.02, (1 - w) * coupling + w * ratio)
        if cur["barge_ticks"] >= BARGE_TICKS:
            cur["barge_ticks"] = 0
            return raw, True
        return 0.0, False

    def _barge_in(self, lane_id: str, level: float):
        """The operator spoke over the head: stop the speech NOW (per lane)."""
        if lane_id in getattr(self, "_speaking", {}):
            log.info("[%s] voice barge-in (rms %.3f) — speech cancelled", lane_id, level)
            self._note("barge_in", lane=lane_id, rms=round(level, 4),
                       coupling=round(float(self._echo_coupling.get(
                           self._output_device(), 1.0)), 4))
            self.cancel_speak(lane_id, "voice barge-in")
            self.ctrl.set_status(lane_id, "you spoke — the head stopped talking")

    def spoken_echo_context(self, lane_id: str) -> dict:
        """What the head said most recently on this lane (for echo rejection)."""
        return dict((getattr(self, "_spoken", {}) or {}).get(lane_id) or {})

    def stop_channel(self, lane_id: str, flush: bool = True):
        cur = self._chan.pop(lane_id, None)
        lane = self.ctrl.lanes[lane_id]
        lane.channel_on = False
        if cur:
            if cur.get("tick"):
                try:
                    GLib.source_remove(cur["tick"])
                except Exception:
                    pass
            clip = b""
            if flush and cur.get("recording") and self._cap is not None \
                    and self._cap["owner"] == ("channel", lane_id):
                clip = cap_slice(self._cap, cur.get("consumed", 0))
            if self._cap is not None and self._cap["owner"] == ("channel", lane_id):
                self._teardown_capture()
            if clip:
                self._transmit(lane_id, clip)
                return
        if self._cap is not None and self._cap["owner"] == ("channel", lane_id):
            self._teardown_capture()
        if not self.muted():
            self._set_state(lane_id, "idle")
        log.info("[%s] channel OFF (capture released)", lane_id)

    # --------------------------------------------------------- TTS (voice-out)
    PENDING_SPEECH_S = 120.0       # a held reply plays if its output returns in time
    ROUTE_WATCH_S = 0.5            # how often the effective route is re-read while playing

    def cancel_speak(self, lane_id: str, reason: str = ""):
        speaking = getattr(self, "_speaking", {})
        h = speaking.get(lane_id)
        if h:
            h["cancel"].set()
            speaking.pop(lane_id, None)
            self.ctrl.set_agent_talking(lane_id, False)
            self._paint_mouth(lane_id, 0.0)
            if not h.get("outcome"):
                self._speech_outcome(lane_id, h, "cancelled",
                                     reason or "cancelled", quiet=True)
        pend = getattr(self, "_pending_speech", {})
        if lane_id in pend and reason not in ("output-recovered",):
            pend.pop(lane_id, None)

    def _paint_mouth(self, lane_id: str, value: float):
        """Send mouth animation updates through the controller's GTK queue."""
        paint = getattr(self.ctrl, "paint_mouth", None)
        if paint is not None and hasattr(self.ctrl, "head_views"):
            paint(lane_id, value)     # floater and/or in-Station head
            return
        ov = self.ctrl.overlays.get(lane_id)
        if not ov:
            return
        dispatch = getattr(self.ctrl, "dispatch_ui", None)
        if dispatch:
            dispatch(("mouth", lane_id), ov.set_mouth, value)
        else:  # small test doubles and older integrations without a controller
            ov.set_mouth(value)

    def _pref(self, name: str):
        """A canonical speech setting (the controller owns them: Observatory operator
        settings, with the app's legacy config.json only as the pre-first-poll bootstrap)."""
        pref = getattr(self.ctrl, "speech_pref", None)
        if callable(pref):
            return pref(name)
        return self.cfg["audio"].get(name, {"tts_engine": "kokoro", "stt_engine": "",
                                            "silence_ms": 3000}[name])

    def bump_epoch_and_invalidate(self, lane_id: str, reason: str = ""):
        """Mute / selection switch / barge-in: supersede the pending send AND
        any in-flight synthesis or playback for this lane (never cross-lane)."""
        self.ctrl.bump_epoch(lane_id, reason=reason)
        self.cancel_speak(lane_id, reason)

    def speak_timeout_s(self, text_len: int, engine: str) -> float:
        eff = (engine or "").lower()
        mpc = self.SLOW_MS_PER_CHAR.get(eff)
        if not mpc:
            return self.TTS_TIMEOUT_S
        return min(self.SLOW_TIMEOUT_MAX_S, self.TTS_TIMEOUT_S + text_len * mpc / 1000.0)

    # Every speech attempt ends in exactly ONE outcome bound to its lane, pane,
    # session and turn (card A1). Only "played" means sound reached the sink —
    # and even that is the sound server's report, not proof a person heard it.
    OUTCOME_TEXT = {
        "played": "played on {output}",
        "cancelled": "stopped ({reason})",
        "synthesis_failed": "the voice could not be made: {reason}",
        "silent_pcm": "the voice engine returned silence — nothing was audible",
        "output_unavailable": "not played: {reason}",
        "output_muted": "not played: {reason}",
        "playback_failed": "playback failed on {output}: {reason}",
        "no_text": "nothing speakable in this reply (code or links only)",
    }

    def _speech_outcome(self, lane_id: str, handle: dict, outcome: str,
                        reason: str = "", quiet: bool = False, **fields) -> dict:
        if handle.get("outcome"):
            return handle["outcome"]
        out = handle.get("out") or {}
        rec = {"lane": lane_id, "outcome": outcome, "reason": str(reason or ""),
               "source": handle.get("source", "auto"),
               "pane": handle.get("pane", ""), "session": handle.get("session", ""),
               "turn": handle.get("turn", ""), "rt_id": handle.get("rt_id", ""),
               "engine": handle.get("engine", ""), "voice": handle.get("voice", ""),
               "output_mode": out.get("mode", ""),
               "output_requested": out.get("device", ""),
               "output_label": out.get("label", ""),
               "output_effective": handle.get("effective_sink", ""),
               "chars": handle.get("chars", 0), "at": round(time.time(), 3)}
        rec.update(fields)
        handle["outcome"] = rec
        if not hasattr(self, "last_outcome"):
            self.last_outcome = {}
        self.last_outcome[lane_id] = rec
        self._note("speech_outcome", lane=lane_id, rt_id=rec["rt_id"],
                   **{k: v for k, v in rec.items() if k not in ("lane", "rt_id")})
        log.info("[%s] speech outcome %s turn=%s output=%s effective=%s %s", lane_id,
                 outcome, rec["turn"] or "-", rec["output_requested"] or "-",
                 rec["output_effective"] or "-", rec["reason"])
        report = getattr(self.ctrl, "note_speech_outcome", None)
        if report is not None and not quiet:
            try:
                report(lane_id, rec, self.OUTCOME_TEXT.get(outcome, outcome).format(
                    output=rec["output_label"] or rec["output_effective"]
                    or rec["output_requested"] or "the output",
                    reason=rec["reason"] or outcome))
            except Exception:
                log.debug("speech outcome report failed", exc_info=True)
        return rec

    def speak(self, lane_id: str, text: str, voice: str = "", engine: str = "",
              meta: dict | None = None):
        """Voice-out a reply on THIS lane only. The output is resolved FIRST:
        a missing, muted or silent output refuses before any synthesis and the
        reply is held so it can play once the output is back (card A4). Clips
        are synthesized ahead in the background and fed into ONE playback
        stream (card E); a pinned engine+voice fails honestly, never
        substitutes."""
        meta = dict(meta or {})
        text = clean_speech(text)[: self.MAX_SPEAK]
        self.bump_epoch_and_invalidate(lane_id, reason="new-speak")
        epoch = self.epoch(lane_id)
        lane = self.ctrl.lanes[lane_id]
        handle: dict = {"cancel": threading.Event(), "source": meta.get("source", "auto"),
                        "pane": meta.get("pane", ""), "session": meta.get("session", ""),
                        "turn": str(meta.get("turn") or ""), "chars": len(text)}
        handle["rt_id"] = (meta.get("rt_id") or self.ctrl.current_rt(lane_id)
                           or self.ctrl.open_round_trip(lane_id))
        rt_id = handle["rt_id"]
        if not text:
            self._speech_outcome(lane_id, handle, "no_text", "")
            return
        # The identity is resolved ONCE, here, for this request: the selected engine and
        # this lane's head's voice for THAT engine, together. A caller that already pinned
        # both (a held reply resuming) keeps them. Never the sidecar's implicit default
        # engine, and never another engine's voice.
        problem = ""
        if engine and voice:
            chosen_engine = engine
        else:
            ident_fn = getattr(self.ctrl, "speech_identity", None)
            ident = ident_fn(lane_id) if callable(ident_fn) else None
            if ident and not engine:
                chosen_engine, voice, problem = ident["engine"], ident["voice"], ident["problem"]
            else:
                chosen_engine = engine or self._pref("tts_engine") or "kokoro"
                voice = voice or (lane.voice if str(chosen_engine).lower() == "kokoro"
                                  or getattr(lane, "voices", None) is None
                                  else (lane.voices or {}).get(str(chosen_engine).lower(), ""))
                if not voice and str(chosen_engine).lower() != "kokoro":
                    problem = (f"{lane.head_name or 'this head'} has no "
                               f"{str(chosen_engine).capitalize()} voice assigned")
        engine, voice = resolve_tts_identity(
            chosen_engine, voice,
            self.ctrl.sidecar_voice_id(chosen_engine)
            if not problem and str(chosen_engine).lower() == "kokoro" else "")
        handle["engine"], handle["voice"] = engine, voice
        handle["head"] = getattr(lane, "head_slug", "")
        out = self.output_truth()
        handle["out"] = out
        if not voice:
            why = problem or f"no concrete default voice is available for {engine}"
            self._speech_outcome(lane_id, handle, "synthesis_failed", why)
            self._err(lane_id, "tts-voice-unknown", why)
            return
        if not out.get("playable"):
            kind = "output_muted" if out.get("state") == devices_mod.OUT_MUTED \
                else "output_unavailable"
            self._speech_outcome(lane_id, handle, kind, out.get("reason") or "")
            self._hold_speech(lane_id, text, voice, engine, meta, epoch, out)
            self._err(lane_id, "output-" + str(out.get("state") or "unavailable"),
                      f"{out.get('reason')}"
                      + (" — this reply will play when it is back (2 min)"
                         if meta.get("source") != "test" else ""))
            return
        pinned = True
        parts = speech_chunks(text) if str(engine).lower() == "kokoro" else [text]
        sidecar = self.cfg["sidecar_base"].rstrip("/")
        handle["started_wall"] = time.time()
        self._speaking[lane_id] = handle
        self._spoken[lane_id] = {"text": text, "start": time.monotonic(), "end": None}
        log.info("[%s] speak start: %d chars engine=%s voice=%s clips=%d output=%s (%s)",
                 lane_id, len(text), engine, voice, len(parts), out.get("device"),
                 out.get("mode"))

        def current():
            return not handle["cancel"].is_set() and self.epoch(lane_id) == epoch

        def superseded():
            return handle["cancel"].is_set() or self._speaking.get(lane_id) is not handle

        def fetch(part: str):
            payload = pinned_tts_payload(part, lane_id, engine, voice)
            req = Request(sidecar + "/speak", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            to = self.speak_timeout_s(len(part), engine)
            try:
                with urlopen(req, timeout=to) as r:
                    return r.status, dict(r.headers), r.read()
            except Exception as e:
                code = getattr(e, "code", None)
                if code in (502, 503):
                    body = b""
                    try:
                        body = e.read()
                    except Exception:
                        pass
                    return code, {}, body
                raise

        def fail(msg, outcome="synthesis_failed", stopped_by_us=False):
            # stopped_by_us: this worker set `cancel` itself to stop a stream it
            # is rejecting — the failure is still THE outcome, not a cancellation
            if ((handle["cancel"].is_set() and not stopped_by_us)
                    or self._speaking.get(lane_id) is not handle
                    or self.epoch(lane_id) != epoch):
                return
            lane.last_spoke = {"engine": "", "voice": voice, "error": str(msg)}
            self._speech_outcome(lane_id, handle, outcome, str(msg))
            self._err(lane_id, {"synthesis_failed": "tts-pinned-failed",
                                "output_muted": "output-muted"}.get(outcome, "playback-failed"),
                      msg)

        # background synthesis: clip i+1 is made WHILE clip i plays (the old
        # loop fetched i+1 synchronously before playing i, so first audio
        # waited for two syntheses)
        results: dict[int, tuple] = {}
        ready = threading.Condition()

        def fetcher():
            for i, part in enumerate(parts):
                if not current() or superseded():
                    break
                try:
                    res = ("ok", fetch(part))
                except Exception as e:
                    res = ("error", e)
                with ready:
                    results[i] = res
                    ready.notify_all()
                if res[0] == "error":
                    break

        def take(i, timeout):
            deadline = time.monotonic() + timeout
            with ready:
                while i not in results:
                    left = deadline - time.monotonic()
                    if left <= 0 or not current():
                        return None
                    ready.wait(min(0.1, left))
                return results.pop(i)

        def worker():
            self.ctrl.set_agent_talking(lane_id, True)
            self.player.device = out.get("device") or ""
            self._note(
                timing.TTS_REQUEST, lane=lane_id, rt_id=rt_id,
                engine=engine, voice=voice, voice_requested=voice,
                voice_effective=voice, chars=len(text), clips=len(parts),
                output_device=out.get("device") or "", output_mode=out.get("mode"),
                output_label=out.get("label") or "", pinned=pinned,
                source=handle["source"], turn=handle["turn"])
            if str(engine).lower() in MOUTH_HOLD_ENGINES:
                threading.Thread(target=self._hold_mouth_until_audio,
                                 args=(lane_id, handle, current), daemon=True,
                                 name=f"tts-mouth-hold-{lane_id}").start()
            threading.Thread(target=fetcher, daemon=True,
                             name=f"tts-fetch-{lane_id}").start()
            stream_name = f"hologramchat-{lane_id}-{uuid.uuid4().hex[:8]}"
            stream = None
            silent_clips = 0
            t_first = time.monotonic()

            def _first_audio(wall):
                if handle.get("first_audio"):
                    return
                handle["first_audio"] = time.monotonic()
                self._note(timing.FIRST_AUDIO_PUSHED, lane=lane_id, rt_id=rt_id,
                           out_device=out.get("device") or "",
                           stream_wall_clock=round(float(wall), 6),
                           pushed_bytes=handle.get("pushed_bytes", 0))

            def _first_nonzero(wall):
                if handle.get("nonzero_audio"):
                    return
                handle["nonzero_audio"] = time.monotonic()
                self._note(timing.FIRST_NONZERO_PCM_PUSHED, lane=lane_id, rt_id=rt_id,
                           out_device=out.get("device") or "",
                           stream_wall_clock=round(float(wall), 6),
                           pushed_bytes=handle.get("pushed_bytes", 0))

            def _sink_played(wall, pos):
                if handle.get("sink_played"):
                    return
                handle["sink_played"] = time.monotonic()
                self._note(timing.FIRST_SINK_PLAYED, lane=lane_id, rt_id=rt_id,
                           out_device=handle.get("effective_sink") or out.get("device"),
                           stream_wall_clock=round(float(wall), 6),
                           sink_position_s=round(float(pos), 4),
                           basis="pulsesink playback position passed the first "
                                 "non-silent sample (sound-server report, not acoustic)")

            def on_rms(v):
                self.levels["output"] = v
                now = time.monotonic()
                self._out_last_at = now
                ring = self._out_levels
                ring.append((now, v))
                while ring and now - ring[0][0] > 2.0:
                    ring.pop(0)
                self._paint_mouth(lane_id, v)
                if v > 0.05 and not handle.get("mouth_onset"):
                    handle["mouth_onset"] = now
                    self._note(timing.MOUTH_ONSET, lane=lane_id, rt_id=rt_id,
                               rms=round(v, 4))

            def route_problem(first: bool = False):
                """Ask the sound server where the stream is NOW and whether that sink
                is muted. None when fine, else (kind, message). Called for the WHOLE
                reply (route watcher), not once: a stream can be moved, its sink can
                vanish (PipeWire then moves it) or be muted mid-reply."""
                info = {}
                for _ in range(8 if first else 1):   # appears a moment after start
                    info = sink_input_for(stream_name)
                    if info or handle["cancel"].is_set():
                        break
                    time.sleep(0.06)
                if not info:
                    if first:
                        self._note("output_route", lane=lane_id, rt_id=rt_id,
                                   requested=out.get("device"), effective="",
                                   mode=out.get("mode"), note="stream not found on the server")
                    return None
                eff = sink_name_for_index(info.get("sink_index"))
                if eff and eff != handle.get("effective_sink"):
                    moved_from = handle.get("effective_sink") or ""
                    handle["effective_sink"] = eff
                    self._note("output_route", lane=lane_id, rt_id=rt_id,
                               requested=out.get("device"), effective=eff,
                               previous=moved_from, mode=out.get("mode"),
                               stream_muted=info.get("mute"), corked=info.get("corked"))
                label = out.get("label") or out.get("device")
                if out.get("mode") == "pinned" and eff \
                        and not devices_mod.same_output_device(eff, out.get("device")):
                    return ("moved",
                            f"the chosen speaker {label!r} was not used — the sound server "
                            f"put the stream on {eff!r} instead, so it was stopped (nothing "
                            "plays anywhere else). Reconnect it, or pick another speaker "
                            "(or Automatic) in Settings → Speaker")
                if info.get("mute") or sink_muted(eff):
                    return ("muted",
                            f"{eff or label} was muted while the head was speaking, so the "
                            "reply was stopped — unmute it and it plays again (2 min)")
                return None

            def route_watch(stream):
                """Runs beside one playback stream until it ends."""
                t0 = time.monotonic()
                while not handle.get("first_audio") and stream.finished is None \
                        and time.monotonic() - t0 < 2.0 and not handle["cancel"].is_set():
                    time.sleep(0.02)
                first = True
                while stream.finished is None and not handle["cancel"].is_set():
                    try:
                        problem = route_problem(first)
                    except Exception:
                        problem = None
                    first = False
                    handle["route_checks"] = handle.get("route_checks", 0) + 1
                    if problem is not None:
                        handle["route_violation"] = problem
                        handle["cancel"].set()
                        return
                    time.sleep(self.ROUTE_WATCH_S)

            outcome = "done"
            try:
                for i in range(len(parts)):
                    if not current() or superseded():
                        return
                    got = take(i, self.speak_timeout_s(len(parts[i]), engine) + 5)
                    if got is None:
                        if current():
                            fail("the voice service did not answer in time")
                        return
                    kind, res = got
                    if kind == "error":
                        fail(str(res))
                        return
                    status, hdrs, body = res
                    if status == 204 or not body:
                        continue
                    if status != 200:
                        try:
                            errtext = json.loads(body.decode()).get("error", f"http {status}")
                        except Exception:
                            errtext = f"http {status}"
                        fail(errtext)
                        return
                    actual_engine = response_header(hdrs, "X-TTS-Engine").lower()
                    if not tts_engine_matches(hdrs, engine):
                        fail(f"sidecar engine mismatch: requested {engine}, received "
                             f"{actual_engine or 'no X-TTS-Engine header'}")
                        return
                    lane.last_spoke = {"engine": actual_engine, "voice": voice,
                                       "voice_label": voice, "error": ""}
                    if i == 0:
                        self._note("tts_first_clip_synthesized", lane=lane_id, rt_id=rt_id,
                                   ms=int((time.monotonic() - t_first) * 1000),
                                   engine=engine, clip_chars=len(parts[i]))
                    try:
                        pcm, rate = wav_to_mono_s16(body)
                    except Exception as e:
                        fail(f"wav decode: {e}")
                        return
                    if rms_i16(pcm) < 0.001:
                        silent_clips += 1
                        continue
                    if not current():
                        return
                    if stream is not None and stream.rate != rate:
                        stream.close_input()
                        r = stream.wait(self.speak_timeout_s(len(text), engine) + 60)
                        stream = None
                        if r != "done":
                            outcome = r
                            break
                    if stream is None:
                        stream = self.player.open(
                            rate, handle["cancel"], on_rms=on_rms,
                            on_first_push=_first_audio, on_first_nonzero=_first_nonzero,
                            on_sink_played=_sink_played, stats=handle,
                            stream_name=stream_name)
                    stream.feed(pcm)
                    if stream is not handle.get("watched_stream"):
                        handle["watched_stream"] = stream
                        threading.Thread(target=route_watch, args=(stream,), daemon=True,
                                         name=f"tts-route-{lane_id}").start()
                if stream is None:
                    if current() and not superseded():
                        self._speech_outcome(
                            lane_id, handle, "silent_pcm",
                            f"{silent_clips} clip(s) were silent")
                        self._err(lane_id, "tts-silent",
                                  f"{engine} returned silent audio for this reply — "
                                  "nothing was audible")
                    return
                stream.close_input()
                outcome = stream.wait(self.speak_timeout_s(len(text), engine) + 60)
                if outcome == "cancelled":
                    return
                if outcome != "done":
                    fail(f"playback {outcome}" + (f": {stream.error}" if stream.error else ""),
                         outcome="playback_failed")
                    return
                if current() and not superseded():
                    self._speech_outcome(
                        lane_id, handle, "played",
                        "sound-server playback finished"
                        + ("" if handle.get("sink_played") else
                           " (no playback-position report)"),
                        sink_reported=bool(handle.get("sink_played")))
                    self._cleanup(lane_id, handle, epoch, final=True)
            finally:
                if stream is not None and stream.finished is None:
                    stream.stop()
                sp = self._spoken.get(lane_id)
                if sp is not None and sp.get("end") is None:
                    sp["end"] = time.monotonic()
                violation = handle.get("route_violation")
                if violation and not handle.get("outcome"):
                    kind, msg = violation
                    fail(msg, outcome="output_muted" if kind == "muted" else "playback_failed",
                         stopped_by_us=True)
                    self._hold_speech(lane_id, text, voice, engine, meta, epoch, out,
                                      wait_change=(kind == "moved"))
                if not handle.get("outcome"):
                    # superseded by a newer epoch without an explicit cancel
                    self._speech_outcome(lane_id, handle, "cancelled",
                                         "superseded by newer voice work", quiet=True)
                self._cleanup(lane_id, handle, epoch)

        threading.Thread(target=worker, daemon=True, name=f"tts-{lane_id}").start()

    def _hold_mouth_until_audio(self, lane_id, handle, current):
        """Chatterbox lane only (MOUTH_HOLD_ENGINES): keep the head's mouth shut
        while the reply is still being synthesized. Stops at the first pushed
        sample (the real envelope takes over), or when this speech ends,
        is cancelled or is superseded. Paints the mouth only — never the
        output level the echo/barge-in gate reads."""
        while (current() and self._speaking.get(lane_id) is handle
               and not handle.get("first_audio") and not handle.get("outcome")):
            self._paint_mouth(lane_id, 0.0)
            time.sleep(MOUTH_HOLD_PERIOD_S)

    def _hold_speech(self, lane_id, text, voice, engine, meta, epoch, out,
                     wait_change: bool = False):
        """Keep a reply that could not be heard. wait_change: the output LOOKED
        usable but the sound server would not play on it (route rejected), so
        resume only after it was seen gone and came back, or another output was
        chosen — never retry the same failing route every poll."""
        if meta.get("source") == "test":
            return
        if not hasattr(self, "_pending_speech"):
            self._pending_speech = {}
        self._pending_speech[lane_id] = {"text": text, "voice": voice, "engine": engine,
                                         "head": getattr(self.ctrl.lanes.get(lane_id),
                                                         "head_slug", "")
                                         if hasattr(self.ctrl, "lanes") else "",
                                         "meta": dict(meta), "epoch": epoch,
                                         "at": time.monotonic(), "state": out.get("state"),
                                         "device": out.get("device"),
                                         "wait_change": bool(wait_change)}

    def drop_held_speech(self, lane_id: str, reason: str) -> bool:
        """Forget a reply held for an unavailable speaker because the lane's speaking
        identity changed (engine or head): it must never replay as someone else."""
        pend = getattr(self, "_pending_speech", {}) or {}
        if pend.pop(lane_id, None) is None:
            return False
        self.ctrl.note_station_line(
            lane_id, f"a reply held for an unavailable speaker was dropped: {reason} — "
                     "use 🔊 Listen on it to hear it with the new voice")
        return True

    def resume_held_speech(self) -> list:
        """Called on every device poll: a reply held because its output was
        missing or muted plays once the output is usable again — but only if
        nothing newer happened on that lane (same epoch) and only within
        PENDING_SPEECH_S, so a forgotten reply never blurts minutes later."""
        resumed = []
        pend = getattr(self, "_pending_speech", {}) or {}
        if not pend:
            return resumed
        out = self.output_truth()
        for lid, p in list(pend.items()):
            if time.monotonic() - p["at"] > self.PENDING_SPEECH_S:
                pend.pop(lid, None)
                self.ctrl.note_station_line(
                    lid, "a reply held for an unavailable speaker expired — use 🔊 Listen "
                         "on it to hear it")
                continue
            if not out.get("playable"):
                p["wait_change"] = False        # seen gone: its return may resume
                continue
            if p.get("wait_change") and out.get("device") == p.get("device"):
                continue
            if self.epoch(lid) != p["epoch"] or self.muted():
                pend.pop(lid, None)
                continue
            sel = getattr(self.ctrl, "selected_tts_engine", None)
            lane = (getattr(self.ctrl, "lanes", {}) or {}).get(lid)
            if (callable(sel) and sel() != p.get("engine")) or (
                    lane is not None and p.get("head")
                    and getattr(lane, "head_slug", "") != p["head"]):
                self.drop_held_speech(lid, "the voice changed while it was held")
                continue
            pend.pop(lid, None)
            self.ctrl.note_station_line(
                lid, f"speaker available again ({out.get('label')}) — playing the held reply")
            GLib.idle_add(lambda l=lid, q=p: (self.speak(
                l, q["text"], voice=q["voice"], engine=q["engine"],
                meta=dict(q["meta"], resumed=True)), False)[1])
            resumed.append(lid)
        return resumed

    def _cleanup(self, lane_id, handle, epoch, final=False):
        # A cancelled/replaced worker can finish after a new TTS handle has
        # started. It may release only UI/audio state that it still owns.
        if self._speaking.get(lane_id) is not handle:
            return
        self._speaking.pop(lane_id, None)
        self.ctrl.set_agent_talking(lane_id, False)
        self.levels["output"] = 0.0
        self._paint_mouth(lane_id, 0.0)
        if final and self.epoch(lane_id) == epoch:
            snap = self.ctrl.latency_snapshot(lane_id)
            log.info("[%s] speak done (audio fully played); round-trip metrics: %s",
                     lane_id, json.dumps((snap or {}).get("metrics") or {}, sort_keys=True))
            spoke = getattr(self.ctrl.lanes[lane_id], "last_spoke", None) or {}
            self.ctrl.note_context(
                lane_id,
                voice_effective=spoke.get("voice") or "",
                engine_effective=spoke.get("engine") or "",
                output_effective=handle.get("effective_sink") or "",
                speak_error=spoke.get("error") or "")
            self._note(
                timing.SPEECH_DONE, lane=lane_id,
                rt_id=handle.get("rt_id", ""),
                voice_effective=spoke.get("voice") or "",
                engine_effective=spoke.get("engine") or "",
                output_effective=handle.get("effective_sink") or "",
                played_s=round((time.monotonic() - handle.get("first_audio",
                                                              time.monotonic())), 3),
                wall_s=round(time.time() - float(handle.get("started_wall")
                                                 or time.time()), 3),
                pushed_bytes=handle.get("pushed_bytes", 0),
                metrics=(snap or {}).get("metrics") or {})
        lane = self.ctrl.lanes[lane_id]
        if final and self.epoch(lane_id) == epoch and lane.voice_state != "muted":
            # a reply that really played clears an older error on this lane
            self._set_state(lane_id, "listening" if lane.channel_on else "idle")
        elif not lane.channel_on and lane.voice_state not in ("error", "muted"):
            self._set_state(lane_id, "idle")

    # --------------------------------------------------------------- misc
    def test_playback(self, lane_id: str = "cli"):
        """Settings 'Speak test': the same path as a reply, on the output that
        is actually selected right now, and the result says which one."""
        out = self.output_truth()
        self.ctrl.note_station_line(
            lane_id, f"speaker test → {out.get('label') or out.get('device') or 'no output'}"
                     f" ({'automatic' if out.get('mode') == 'auto' else 'chosen'}"
                     f"{'' if out.get('playable') else ', ' + str(out.get('state'))})")
        self.speak(lane_id, "This is the HologramChat speaker test, on "
                            + (out.get("label") or "the selected output") + ".",
                   meta={"source": "test"})
        return out

    def test_mic_level(self, lane_id: str = ""):
        """One-shot 1.2 s level reading for the Station mic test (never keeps
        the mic open). Reports WHICH device was probed and whether it produced
        any signal at all, so a dead input can never be called 'working'."""
        thr = float(self.cfg["audio"].get("vad_on_rms", RMS_THRESHOLD_DEFAULT))
        truth = self.input_device_state()
        res = {"peak": 0.0, "err": "", "device": truth.get("device", ""),
               "label": truth.get("label", ""), "threshold": thr,
               "test_input": bool(truth.get("test_input")), "no_signal": True}
        if lane_id not in self.ctrl.lanes:
            lane_id = (getattr(self.ctrl, "last_lane_touched", "")
                       if getattr(self.ctrl, "last_lane_touched", "") in self.ctrl.lanes
                       else next(iter(self.ctrl.lanes), "cli"))
        if not truth.get("usable"):
            res["err"] = self.input_block_reason() or "no usable microphone"
            return res
        if self._cap is not None:
            res["peak"] = round(float(self.levels["input"]), 4)
            res["no_signal"] = res["peak"] < thr
            res["shared_capture"] = True
            return res
        owner = ("test", lane_id)
        if not self._open_capture(owner):
            res["err"] = (self.input_block_reason()
                          or "could not open microphone (busy?)")
            return res

        def sample():
            try:
                peak = 0.0
                t0 = time.monotonic()
                while time.monotonic() - t0 < 1.2:
                    current = self.capture_owner()
                    if current != owner:
                        res["err"] = "microphone capture ended during the test"
                        return
                    peak = max(peak, self.levels["input"])
                    time.sleep(0.05)
                res["peak"] = round(float(peak), 4)
                res["no_signal"] = peak < thr
            except Exception as e:
                res["err"] = f"mic test failed: {e}"
            finally:
                if self.capture_owner() == owner:
                    self._teardown_capture()
                ev.set()

        ev = threading.Event()
        threading.Thread(target=sample, daemon=True).start()
        if not ev.wait(2.5):
            res["err"] = "microphone test timed out; capture was cancelled"
            if self.capture_owner() == owner:
                self.cancel_lane_capture(lane_id, "mic test timeout")
        return res

    # ------------------------------------------------------- mute / hide
    def set_mute_all(self, on: bool, already_invalidated: bool = False):
        """Station 'Mute all voice' (card A: mute must actually take the audio
        down, not just repaint the button). ON: every lane's speech is cancelled
        and every hands-free channel is closed so NO capture continues; the
        operator's stored channel preference is not rewritten — reopening the
        channel after unmuting is an explicit act. OFF: states return to idle."""
        if on:
            if not already_invalidated:
                for lid in self.ctrl.lanes:
                    self.ctrl.invalidate_lane(lid, "muted")
            for lid in list(self._speaking):
                self.cancel_speak(lid, "muted")
            for lid in list(self._chan):
                self.stop_channel(lid, flush=False)
            if self._cap is not None:
                self._teardown_capture()
            for lid in self.ctrl.lanes:
                self._set_state(lid, "muted")
            log.info("voice muted: capture stopped, playback cancelled")
        else:
            # A callback queued just before the mute must remain stale even
            # after the operator unmutes.
            if not already_invalidated:
                for lid in self.ctrl.lanes:
                    self.ctrl.invalidate_lane(lid, "unmuted")
            for lid in self.ctrl.lanes:
                self._set_state(lid, "idle")
            log.info("voice unmuted: idle (channels stay closed until re-opened)")

    def lane_hidden(self, lane_id: str, already_invalidated: bool = False):
        """A head was hidden (second head off / lane closed): that lane must
        keep NO microphone and NO playback. Capture owned by another visible
        lane is left alone (one owner, never stolen)."""
        lane = self.ctrl.lanes.get(lane_id)
        if lane is not None and not already_invalidated:
            self.ctrl.invalidate_lane(lane_id, "head hidden")
        if lane is not None and lane.channel_on:
            self.stop_channel(lane_id, flush=False)
        if lane_id in self._speaking:
            self.cancel_speak(lane_id, "head hidden")
        own = self.capture_owner()
        if own and own[1] == lane_id:
            self._teardown_capture()
        if lane_id in self.ctrl.lanes:
            self.ctrl.lanes[lane_id].voice_state = "idle"
        log.info("[%s] head hidden — mic/playback for this lane released", lane_id)

    def input_selection_changed(self):
        """Clear transient refusal paint after an explicit input correction.

        The original failure stays in Station's transcript; only an inactive
        lane's button state returns to idle so the operator can retry.
        """
        owner = self.capture_owner()
        if owner is not None:
            lid = owner[1]
            self.ctrl.invalidate_lane(lid, "input selection changed")
            if owner[0] == "channel":
                self.stop_channel(lid, flush=False)
            else:
                self._teardown_capture()
                self._set_state(lid, "idle")
            self.ctrl.note_station_line(
                lid, "microphone selection changed — the previous capture was "
                "cancelled; press to start again")
        if self._cap is not None:
            return
        if self.muted():
            return
        for lid, lane in self.ctrl.lanes.items():
            if lane.voice_state == "error" and not lane.channel_on:
                self._set_state(lid, "idle")

    def shutdown(self):
        try:
            GLib.source_remove(self._dev_id)
        except Exception:
            pass
        for lid in list(self._chan):
            self.stop_channel(lid, flush=False)
        for lid in list(self._speaking):
            self.cancel_speak(lid, "shutdown")
        self._teardown_capture()
        log.info("audio engine shut down")
