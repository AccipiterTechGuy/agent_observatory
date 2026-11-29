"""Round-trip timing journal (card §4): honest event timestamps, computed here.

The previous evidence (docs/train/desktop_head_station_2026-10/…/five_results.json)
labelled `speak_start_at - sent_at` as `final_ready_to_first_audio_s` and called
the first-clip *synthesis* milliseconds the final-ready→audible interval.
Neither is that quantity, so this module records the events separately and
computes the intervals from them:

    ptt_down | vad_speech_start      the operator started / started being heard
    speech_actual_end                 last above-threshold input-buffer estimate
    ptt_release | vad_deadline        control release / VAD silence deadline
    speech_end                        segmentation endpoint after either control
    clip_captured                    how much audio, from WHICH device, TEST flag
    stt_start / stt_done             local measurement + the sidecar's own report
    send_start / sent                guarded send and the committed turn identity
    final_ready                      the matching FINAL reply text existed
    tts_request                      first /speak call for that reply was made
    first_audio_pushed               first bytes handed to the output device
    mouth_onset                      first non-silent envelope reached the avatar
    speech_done                      playback finished

Clocks: every event carries `wall` (CLOCK_REALTIME seconds, what the report and
any external measurement compare against) and `mono` (CLOCK_MONOTONIC, used for
durations so an NTP adjustment can never fake a negative latency). All desktop
events come from ONE process on ONE host, so the two clocks are the same clock;
an external probe (the browser baseline, or the output-device onset capture)
runs on the same host and its `wall` is directly comparable — the offset between
its mono/wall pair is measured and stored with the samples, never assumed zero.

Wait vs work is kept apart on purpose: model generation wait (sent →
final_ready) is NOT latency of the voice pipeline, and the VAD silence deadline
(speech_end → segment finalized) is NOT model time either.
"""
from __future__ import annotations

import json
import os
import statistics
import threading
import time
from dataclasses import dataclass, field

# names in canonical order; also the metric vocabulary of the final report
PTT_DOWN = "ptt_down"
VAD_SPEECH_START = "vad_speech_start"
VAD_SEGMENT_END = "vad_segment_end"
SPEECH_END = "speech_end"
CLIP_CAPTURED = "clip_captured"
STT_START = "stt_start"
STT_DONE = "stt_done"
SEND_START = "send_start"
SENT = "sent"                     # agent lane: guarded send acknowledged
REQUEST_SENT = "request_sent"        # local head: request submitted
REQUEST_ACK = "request_ack"          # local head: response head / first delta
RESPONSE_COMPLETE = "response_complete"  # local head: full text collected
FINAL_READY = "final_ready"
TTS_REQUEST = "tts_request"
FIRST_AUDIO_PUSHED = "first_audio_pushed"
# ---- audio-output endpoints: ENQUEUE is not AUDIBLE (supervisor round #5,
# item 2). first_audio_pushed is the first push-buffer accepted by appsrc - it
# can run more than a second ahead of real signal when a clip starts with
# silence - so the non-silent handover and the device-measured onset get their
# own names and their own metric columns.
FIRST_NONZERO_PCM_PUSHED = "first_nonzero_pcm_pushed"
FIRST_AUDIBLE_DEVICE = "first_audible_device"
# the sink's playback position passed the first non-silent sample: the sound
# server's own report that it played that sample to the device. Closer to the
# speaker than any push event, still NOT an acoustic measurement.
FIRST_SINK_PLAYED = "first_sink_played"
# ---- estimated end of voiced speech vs the CONTROL events that follow it
SPEECH_ACTUAL_END = "speech_actual_end"   # last above-threshold input buffer estimate
PTT_RELEASE = "ptt_release"               # operator let go (control)
VAD_DEADLINE = "vad_deadline"             # silence deadline fired (control)
MOUTH_ONSET = "mouth_onset"
SPEECH_DONE = "speech_done"
MODEL_WAIT = "model_wait_note"

EVENT_ORDER = [PTT_DOWN, VAD_SPEECH_START, SPEECH_ACTUAL_END, PTT_RELEASE,
               VAD_DEADLINE, SPEECH_END, CLIP_CAPTURED, STT_START,
               STT_DONE, SEND_START, SENT, VAD_SEGMENT_END, FINAL_READY,
               TTS_REQUEST, FIRST_AUDIO_PUSHED, FIRST_NONZERO_PCM_PUSHED,
               FIRST_SINK_PLAYED, FIRST_AUDIBLE_DEVICE, MOUTH_ONSET, SPEECH_DONE,
               REQUEST_SENT, REQUEST_ACK, RESPONSE_COMPLETE]


@dataclass
class RoundTrip:
    """Every event of one utterance, keyed by a short id stamped at capture."""
    rt_id: str
    lane: str = ""
    events: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)     # conditions of THIS sample

    def add(self, name: str, **fields):
        """Record an event. The endpoint used by every interval is the FIRST
        sighting; a later re-add of the same name (a re-read poll, an extra
        stage of a staged request) enriches the fields but MUST NOT move the
        clock. That invariant is what keeps 'sent -> final_ready' honest when a
        helper stamps SENT more than once (SU round #5 item 3)."""
        ev = self.events.setdefault(name, {"n": 0})
        first = ev.get("n", 0) == 0
        ev["n"] = ev.get("n", 0) + 1
        if first:
            ev["wall"] = time.time()
            ev["mono"] = time.monotonic()
            ev["first_wall"] = ev["wall"]
            ev["first_mono"] = ev["mono"]
        else:
            # enrich, never rebase: the interval endpoints keep using the first
            # sighting, while last_* record the most recent one for the audit
            # trail (a stale copy of the first value here once made a test
            # report "the re-add did nothing" when it really did).
            now_w, now_m = time.time(), time.monotonic()
            ev["last_wall"] = now_w
            ev["last_mono"] = now_m
            ev["wall"] = ev.get("first_wall", now_w)
            ev["mono"] = ev.get("first_mono", now_m)
            seen = ev.get("stages_seen")
            if seen is None:
                ev["stages_seen"] = [ev.get("stage")] if ev.get("stage") else []
        if not first and ev.get("stage"):
            ev.setdefault("stages_seen", []).append(ev["stage"])
        ev.update(fields)
        ev["name"] = name
        return ev

    def at(self, name: str, key: str = "mono", default=None):
        return self.events.get(name, {}).get(key, default)

    def wall(self, name: str, default=None):
        return self.events.get(name, {}).get("wall", default)

    def interval(self, a: str, b: str):
        """b - a in seconds from the MONOTONIC clock (None if either is
        missing — a metric is never invented to fill a gap)."""
        x, y = self.at(a), self.at(b)
        if x is None or y is None:
            return None
        return round(float(y) - float(x), 4)

    def metrics(self) -> dict:
        """The named quantities of card §4. Only intervals whose two endpoints
        were both observed are returned."""
        m = {
            "speech_end_to_stt_done_s": self.interval(SPEECH_END, STT_DONE),
            "stt_ms_local": (None if self.at(STT_DONE) is None or self.at(STT_START) is None
                             else round((self.at(STT_DONE) - self.at(STT_START)) * 1000)),
            "stt_done_to_sent_s": self.interval(STT_DONE, SENT),
            "sent_to_final_ready_s": self.interval(SENT, FINAL_READY),   # model wait
            "request_to_final_ready_s": self.interval(REQUEST_SENT, FINAL_READY),
            "request_to_response_complete_s": self.interval(REQUEST_SENT, RESPONSE_COMPLETE),
            "request_to_first_delta_s": self.interval(REQUEST_SENT, REQUEST_ACK),
            "final_ready_to_tts_request_s": self.interval(FINAL_READY, TTS_REQUEST),
            # THE acceptance metric: final reply ready -> first audio at device
            # ENQUEUE metric - kept under its true name (this is what the old
            # evidence called "first audio": the first PCM accepted by appsrc).
            "final_ready_to_first_audio_pushed_s": self.interval(FINAL_READY, FIRST_AUDIO_PUSHED),
            "final_ready_to_nonzero_pcm_s": self.interval(FINAL_READY, FIRST_NONZERO_PCM_PUSHED),
            "final_ready_to_first_audible_device_s": self.interval(FINAL_READY, FIRST_AUDIBLE_DEVICE),
            "first_pushed_to_nonzero_pcm_s": self.interval(FIRST_AUDIO_PUSHED, FIRST_NONZERO_PCM_PUSHED),
            "final_ready_to_mouth_onset_s": self.interval(FINAL_READY, MOUTH_ONSET),
            "speech_end_to_first_audio_s": self.interval(SPEECH_END, FIRST_AUDIO_PUSHED),
            "speech_end_to_mouth_onset_s": self.interval(SPEECH_END, MOUTH_ONSET),
            "utterance_played_s": self.events.get(SPEECH_DONE, {}).get("played_s"),
        }
        return {k: v for k, v in m.items() if v is not None}

    def metrics_with_aliases(self) -> dict:
        m = dict(self.metrics())
        # LEGACY NAME (kept only so old evidence tables can be regenerated): it
        # is the ENQUEUE interval, NOT an audible measurement.
        if "final_ready_to_first_audio_pushed_s" in m:
            m["final_ready_to_first_audio_s"] = m["final_ready_to_first_audio_pushed_s"]
        return m

    def as_dict(self) -> dict:
        return {"rt_id": self.rt_id, "lane": self.lane,
                "context": dict(self.context),
                "events": {k: {kk: vv for kk, vv in v.items() if kk != "mono"}
                           for k, v in self.events.items()},
                "events_mono": {k: v.get("mono") for k, v in self.events.items()},
                "metrics": self.metrics(),
                "metric_names_are_exact": True}


class TimingJournal:
    """In-memory round trips + an append-only JSONL file (raw event data is
    RETAINED, card §4), safe to call from any thread."""

    def __init__(self, path: str = "", keep: int = 60):
        self.path = path
        self.keep = int(keep)
        # event() may need to create the first round trip while holding the
        # journal lock. open_rt() uses the same lock, so it must be reentrant to
        # keep that first event atomic without deadlocking GTK/capture workers.
        self._lock = threading.RLock()
        self._file_lock = threading.Lock()
        self.rt: dict[str, RoundTrip] = {}
        self.order: list[str] = []
        self.current: dict[str, str] = {}      # lane -> open rt_id
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)

    # ------------------------------------------------------------- identity
    def open_rt(self, lane: str, rt_id: str = "") -> str:
        rt_id = rt_id or f"{lane}-{time.strftime('%H%M%S')}-{int(time.monotonic()*1000)%100000}"
        with self._lock:
            self.rt[rt_id] = RoundTrip(rt_id=rt_id, lane=lane)
            self.order.append(rt_id)
            for old in self.order[:-self.keep]:
                self.rt.pop(old, None)
            self.current[lane] = rt_id
        return rt_id

    def current_rt(self, lane: str) -> str:
        with self._lock:
            return self.current.get(lane, "")

    # ---------------------------------------------------------------- events
    def set_context(self, rt_id: str, **fields):
        """Stamp the CONDITIONS (voice, devices, thresholds, warm/cold) on a
        round trip: a latency number without them is not evidence."""
        if not rt_id:
            return
        with self._lock:
            rt = self.rt.get(rt_id)
            if rt is None:
                return
            rt.context.update({k: v for k, v in fields.items() if v is not None})
        try:
            self._write({"rt_id": rt_id, "name": "_context", "wall": time.time(),
                         **{k: v for k, v in rt.context.items()}})
        except Exception:
            pass

    def event(self, name: str, lane: str = "", rt_id: str = "", **fields):
        with self._lock:
            rid = rt_id or self.current.get(lane) or self.open_rt(lane or "app")
            if rid not in self.rt:
                self.rt[rid] = RoundTrip(rt_id=rid, lane=lane)
                self.order.append(rid)
                self.current[lane or rid] = rid
            rt = self.rt[rid]
            ev = rt.add(name, **fields)
        self._write({"rt_id": rid, **ev})
        return rid

    def _write(self, rec: dict):
        if not self.path:
            return
        try:
            with self._file_lock:
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:
            pass      # timing must never break a voice round trip

    # --------------------------------------------------------------- reports
    def snapshot(self, lane: str = "", last: int = 0) -> list[dict]:
        with self._lock:
            ids = [i for i in self.order if i in self.rt
                   and (not lane or self.rt[i].lane == lane)]
            if last:
                ids = ids[-last:]
            return [self.rt[i].as_dict() for i in ids]

    def latest(self, lane: str = "") -> dict:
        s = self.snapshot(lane=lane, last=1)
        return s[-1] if s else {}

    @staticmethod
    def summarise(rows: list[dict], keys=(
            "speech_end_to_stt_done_s", "stt_done_to_sent_s",
            "sent_to_final_ready_s", "request_to_final_ready_s",
            "request_to_response_complete_s",
            "final_ready_to_first_audio_pushed_s",
            "final_ready_to_nonzero_pcm_s",
            "first_pushed_to_nonzero_pcm_s",
            "final_ready_to_first_audible_device_s",
            "final_ready_to_mouth_onset_s", "speech_end_to_first_audio_s",
            # legacy name, so journals written before the round-#5 rename still
            # summarise; it always meant the ENQUEUE interval
            "final_ready_to_first_audio_s")) -> dict:
        """median/max over samples that actually measured the interval."""
        out = {}
        for k in keys:
            vals = [r["metrics"][k] for r in rows
                    if isinstance(r.get("metrics"), dict) and r["metrics"].get(k) is not None]
            if not vals:
                continue
            out[k] = {"n": len(vals), "median": round(statistics.median(vals), 3),
                      "max": round(max(vals), 3), "min": round(min(vals), 3),
                      "values": [round(v, 3) for v in vals]}
        return out
