#!/usr/bin/env python3
"""Substantiate (or withdraw) the desktop "first audible" claim at the DEVICE.

Supervisor review round #5, item 2: every desktop number so far used
``final_ready -> first_audio_pushed``, i.e. the first ``push-buffer`` accepted by
appsrc. Measured against the output monitor that stamp ran up to 1.207 s BEFORE
the first non-zero PCM, so it is an ENQUEUE latency, not an audible one. This
script measures the same interval at the device, with a calibrated capture
(``onset_probe.CalibratedMonitor`` - burst at a known wall time, origin computed
from it, never assumed), and lines it up with the app's own journal, so each row
carries all three endpoints from ONE clock:

  final_ready            (journal, wall)
  first_audio_pushed     (journal)  - enqueue
  first_nonzero_pcm      (journal)  - first non-silent chunk handed over
  first_audible_device   (monitor)  - first real sound at the speakers

Run it with the app you want measured already up, e.g.

  DISPLAY=:0 python3 qa/live_battery.py --config $QA --samples 5 &
  DISPLAY=:0 python3 qa/output_onset.py --device alsa_output.pci...stereo-fx \\
      --battery-args "--config $QA --samples 5" --out evidence.json
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from onset_probe import CalibratedMonitor  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))   # agent_observatory
from heads.config import state_dir  # noqa: E402

JOURNAL = os.path.join(state_dir(), "timing", "round_trips.jsonl")
WANT = ("final_ready", "first_audio_pushed", "first_nonzero_pcm_pushed",
        "mouth_onset", "speech_done", "sent", "request_sent",
        "request_ack", "response_complete", "stt_done")
# ^ speech_done carries the OUT device the reply was played on, which the
# validity guard below compares against the monitored sink.


def count_app_instances() -> int:
    """How many heads APP processes are alive.

    NOT `pgrep -f <pattern>`: this script is launched by a shell whose own
    command line contains the app invocation (it just did, aborting a valid
    run with count=2 while exactly one app was up). Count real interpreters
    running the module, by exec name, and never a shell wrapper.
    """
    out = subprocess.run(["ps", "-eo", "comm=,args="],
                         capture_output=True, text=True).stdout
    n = 0
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        comm, args = parts
        if not comm.startswith("python"):
            continue                      # skip bash/sh/setsid wrappers
        if "-m heads" in args or args.strip().endswith("bin/heads"):
            n += 1
    return n


def read_rows(offset: int) -> list:
    out = []
    if not os.path.exists(JOURNAL):
        return out
    with open(JOURNAL, "r", encoding="utf-8") as fh:
        for i, line in enumerate(fh):
            if i < offset:
                continue
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def group(rows: list) -> dict:
    """rt_id -> {event_name: first-sighting row}, plus the reply text."""
    per = {}
    for r in rows:
        rt = r.get("rt_id") or ""
        if not rt:
            continue
        d = per.setdefault(rt, {})
        name = r.get("name")
        if name in WANT and name not in d:
            d[name] = r
        if name == "final_ready" and r.get("text"):
            d["reply"] = str(r.get("text"))[:90]
        if name == "request_sent":
            d["backend"] = r.get("backend")
    return per


def measurement_ok(doc: dict, battery_exit: int | None, min_rows: int) -> bool:
    """Missing/failed round trips can never be a successful measurement run."""
    return bool(
        battery_exit in (None, 0)
        and (doc.get("calibration") or {}).get("calibrated")
        and ((doc.get("summary") or {}).get("device_validity") or {}).get("valid")
        and int(doc.get("rows_with_valid_onset") or 0) >= max(1, int(min_rows)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", required=True,
                    help="output sink whose .monitor is measured (the playing device)")
    ap.add_argument("--battery-args", default="",
                    help="quoted args for qa/live_battery.py; run while capturing")
    ap.add_argument("--out", default="/home/user/.hermes/cache/scratch/output_onset.json")
    ap.add_argument("--min-rows", type=int, default=5,
                    help="card §4 asks for >=5 real replies. MORE samples are "
                         "REQUESTED than required (a round trip that never "
                         "reaches final_ready costs an attempt, not the "
                         "measurement); the number REPORTED is the rows that "
                         "produced a valid onset - never padded")
    ap.add_argument("--tail-sleep", type=float, default=25.0,
                    help="seconds the capture stays open after the battery ends, "
                         "so the last reply's audio is inside the recording")
    ap.add_argument("--journal-offset", type=int, default=-1,
                    help="line offset to read from; default: wherever the journal "
                         "stands when this script starts")
    a = ap.parse_args()

    out_path = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    monitor_evidence = os.path.splitext(out_path)[0] + "_monitor"
    os.makedirs(monitor_evidence, exist_ok=True)

    offset = a.journal_offset if a.journal_offset >= 0 else sum(
        1 for _ in open(JOURNAL, "r", encoding="utf-8")) if os.path.exists(JOURNAL) else 0

    # PREMISES, checked not assumed. Two Station instances on one display make
    # every coordinate click ambiguous and split capture ownership (that is what
    # invalidated a 5-sample run: a detached app from the previous attempt was
    # still alive), and a leaked recorder from an earlier crash would hold the
    # device and silently pollute the capture.
    live = str(count_app_instances())
    if int(live) > 1:
        print(json.dumps({"abort": "more than one heads instance alive",
                          "count": int(live),
                          "why": "clicks and capture ownership become ambiguous; "
                                 "measure one instance at a time"}), flush=True)
        return 3
    pre = subprocess.run(["pactl", "list", "source-outputs"],
                         capture_output=True, text=True).stdout
    # Only streams the APP owns are a conflict; this script's own monitor
    # recorder is not (counting it aborted every run).
    blocks = [b for b in pre.split("\n\n") if b.strip()]
    pre_n = len([b for b in blocks
                 if (("desktop" in b.lower() and "head" in b.lower())
                     or "holo" in b.lower())
                 and ".monitor" not in b.lower()])
    if pre_n:
        print(json.dumps({"abort": "output device already has %d capture stream(s)"
                                 " before this measurement" % pre_n,
                          "detail": pre.splitlines(),
                          "why": "a leaked recorder would hold the device and "
                                 "make the onset meaningless; kill stray "
                                 "parec/pactl processes first"}), flush=True)
        return 3

    def _die(*_a):
        try:
            if mon is not None:
                mon.stop()
        except Exception:
            pass
        raise SystemExit(130)
    mon = CalibratedMonitor(a.device, out_dir=monitor_evidence)
    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, _die)
        except Exception:
            pass
    mon.start(max_s=3600)      # covers the battery plus the tail window
    cal = mon.calibrate(sink_for_playback=a.device)
    print("calibration:", json.dumps(cal), flush=True)
    if not cal.get("calibrated"):
        mon.stop()
        json.dump({"calibration": cal, "raw_monitor_wav": mon.wav,
                   "rows": []}, open(out_path, "w"), indent=1)
        return 2

    # Request more attempts than the card requires: the 5th round trip in the
    # rework-#7 run never reached final_ready inside the battery's own reply
    # timeout, and with exactly-five asked for, that left n=4.
    bat_args = a.battery_args
    if a.min_rows > 0 and "--samples" in bat_args:
        import re as _re
        cur = [int(x) for x in _re.findall(r"--samples +(\d+)", bat_args)]
        if cur and cur[0] < a.min_rows + 3:
            bat_args = _re.sub(r"--samples +\d+",
                               "--samples %d" % (a.min_rows + 3), bat_args)
            print("battery attempts bumped to satisfy n>=%d: %s"
                  % (a.min_rows, bat_args), flush=True)

    battery = None
    if bat_args:
        battery = subprocess.Popen(
            ["/usr/bin/python3", os.path.join(HERE, "live_battery.py")]
            + bat_args.split(),
            env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")})
        print("battery pid", battery.pid, flush=True)
        battery.wait()
        time.sleep(a.tail_sleep)  # let the tail of the last reply hit the device
    mon.stop()

    per = group(read_rows(offset))
    rows = []
    for rt, d in sorted(per.items(), key=lambda kv: kv[1].get(
            "final_ready", {}).get("wall", 0)):
        fr = d.get("final_ready")
        if not fr:
            continue
        f_wall = float(fr["wall"])
        push = d.get("first_audio_pushed", {}).get("wall")
        nz = d.get("first_nonzero_pcm_pushed", {}).get("wall")
        onset_detail = mon.onset_after_interval(f_wall)
        onset = onset_detail["center_wall"] if onset_detail else None
        idx = onset_detail["sample_index"] if onset_detail else None
        low_wall = onset_detail["low_wall"] if onset_detail else None
        high_wall = onset_detail["high_wall"] if onset_detail else None
        # Which device the app SAID it played on (journal), vs the sink this
        # capture is watching. A mismatch means a null onset means "wrong
        # device", NOT "the app was silent" - the distinction that was missing
        # when five samples came back null because of a QA config key typo.
        played_on = (d.get("first_audio_pushed", {}).get("out_device")
                     or d.get("speech_done", {}).get("out_device") or "")
        dev_state = ("measured" if played_on == a.device else
                     ("unknown" if not played_on else "MISMATCH"))
        rows.append({
            "rt_id": rt,
            "backend": d.get("backend") or "agent",
            "reply": d.get("reply", ""),
            "journal_output_device": played_on,
            "measured_sink": a.device,
            "device_agreement": dev_state,
            "final_ready_wall": round(f_wall, 4),
            "first_audio_pushed_wall": round(float(push), 4) if push else None,
            "first_nonzero_pcm_wall": round(float(nz), 4) if nz else None,
            "device_onset_wall": round(onset, 4) if onset else None,
            "device_onset_wall_low": round(low_wall, 4) if low_wall else None,
            "device_onset_wall_high": round(high_wall, 4) if high_wall else None,
            "onset_uncertainty_s": (round(onset_detail["uncertainty_s"], 4)
                                    if onset_detail else None),
            "final_ready_to_first_audio_pushed_s":
                round(float(push) - f_wall, 4) if push else None,
            "final_ready_to_nonzero_pcm_s":
                round(float(nz) - f_wall, 4) if nz else None,
            "final_ready_to_first_audible_device_s":
                round(onset - f_wall, 4) if onset else None,
            "final_ready_to_first_audible_device_low_s":
                round(low_wall - f_wall, 4) if low_wall else None,
            "final_ready_to_first_audible_device_high_s":
                round(high_wall - f_wall, 4) if high_wall else None,
            "enqueue_to_device_s":
                round(onset - float(push), 4) if (onset and push) else None,
            "nonzero_pcm_to_device_s":
                round(onset - float(nz), 4) if (onset and nz) else None,
            "enqueue_to_device_high_s":
                round(high_wall - float(push), 4) if (high_wall and push) else None,
            "raw_monitor_wav": mon.wav,
        })

    def agg(key):
        v = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
        if not v:
            return None
        return {"n": len(v), "median": round(statistics.median(v), 4),
                "min": round(min(v), 4), "max": round(max(v), 4), "values": v}

    summary = {k: agg(k) for k in (
        "final_ready_to_first_audio_pushed_s", "final_ready_to_nonzero_pcm_s",
        "final_ready_to_first_audible_device_s",
        "final_ready_to_first_audible_device_high_s",
        "enqueue_to_device_s", "enqueue_to_device_high_s")}
    # A NULL audible column is only meaningful if the capture was watching the
    # device the app actually played to. State it, do not let the reader infer.
    agree = [r.get("device_agreement") for r in rows]
    mismatch = agree.count("MISMATCH")
    audible_any = any(r.get("final_ready_to_first_audible_device_s") is not None
                      for r in rows)
    if mismatch:
        validity = {"valid": False, "rows": len(rows), "mismatch_rows": mismatch,
                    "reason": "the journal says the reply played on a different "
                              "sink than the one being monitored - null onsets "
                              "would be meaningless here"}
    elif not agree:
        validity = {"valid": False, "rows": 0,
                    "reason": "no round trip reached final_ready in the capture "
                              "window"}
    elif not audible_any and "unknown" in agree:
        validity = {"valid": None, "rows": len(rows),
                    "reason": "no onset found and the app did not record its "
                              "output device for every row - inconclusive"}
    elif not audible_any:
        validity = {"valid": True, "rows": len(rows), "conclusion":
                    "capture was on the played-to device and found NO audible "
                    "onset after final ready: the reply really was not voiced "
                    "(or arrived later than the capture window)"}
    else:
        validity = {"valid": True, "rows": len(rows), "conclusion":
                    "onsets measured on the same sink the journal names"}
    summary["device_validity"] = validity
    doc = {"calibration": mon.calibration, "device": a.device,
        "raw_monitor_wav": mon.wav,
        "uncertainty_policy": "retain the absolute onset interval for every row; "
                              "acceptance uses the upper latency bound",
        "battery_args_requested": bat_args,
        "round_trips_seen": len(per),
        "rows_with_final_ready": len(rows),
        "rows_with_valid_onset": len([r for r in rows
                                      if r.get(
                                          "final_ready_to_first_audible_device_s")
                                      is not None]),
        "n_policy": "reported n = round trips that reached final_ready AND have a "
                    "device-measured onset on the journal's own output sink; "
                    "failures are counted and disclosed, never dropped silently",
           "journal": JOURNAL, "rows": rows, "summary": summary,
           "metric_meaning": {
               "final_ready_to_first_audio_pushed_s":
                   "ENQUEUE: first push-buffer accepted by appsrc (the metric the "
                   "earlier evidence called 'first audio' - NOT audible)",
               "final_ready_to_nonzero_pcm_s":
                   "first NON-SILENT chunk handed over (still enqueue-side)",
               "final_ready_to_first_audible_device_s":
                   "AUDIBLE: first over-threshold window on the device monitor, "
                   "capture origin calibrated by a burst of known wall time",
               "enqueue_to_device_s":
                   "how much the old enqueue metric under-reported"},
           "uncertainty_s": mon.calibration.get("uncertainty_s")}
    doc["battery_exit"] = battery.returncode if battery else None
    doc["measurement_ok"] = measurement_ok(doc, doc["battery_exit"], a.min_rows)
    json.dump(doc, open(out_path, "w"), indent=1)
    print(json.dumps(summary, indent=1))
    print("wrote", out_path, "rows", len(rows), "raw capture", mon.wav)
    return 0 if doc["measurement_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
