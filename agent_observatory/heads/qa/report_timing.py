#!/usr/bin/env python3
"""Timing report from the desktop app's own journal (card §4).

Reads <heads state dir>/timing/round_trips.jsonl (raw events, one line
per event, plus a `_context` line per round trip carrying the conditions) and
prints markdown: per-sample endpoints, the computed intervals, median/max per
condition, the effective model/voice/devices, and — deliberately — the corrected
label versus what the old evidence called the same quantity.

  /usr/bin/python3 heads/qa/report_timing.py [--lane cli] [--target-median 1.5]
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))                 # agent_observatory
from heads.config import state_dir  # noqa: E402

JOURNAL = os.path.join(state_dir(), "timing", "round_trips.jsonl")

METRICS = [
    ("speech_end_to_stt_done_s", "speech end → transcript ready"),
    ("stt_done_to_sent_s", "transcript → guarded send committed"),
    ("sent_to_final_ready_s", "MODEL WAIT (agent lane): send ack → final reply ready"),
    ("request_to_final_ready_s", "MODEL WAIT (local head): request submitted → ready"),
    ("final_ready_to_tts_request_s", "final ready → /speak request"),
    ("final_ready_to_first_audio_pushed_s", "final ready → first PCM ENQUEUED (NOT audible)"),
    ("final_ready_to_nonzero_pcm_s", "final ready → first NON-SILENT PCM enqueued"),
    ("final_ready_to_first_audible_device_s", "FINAL READY → FIRST AUDIBLE AT DEVICE"),
    ("final_ready_to_mouth_onset_s", "final ready → mouth onset"),
    ("speech_end_to_first_audio_s", "speech end → first audio (whole chain)"),
]


def load(path: str = JOURNAL):
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, "r", encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if ln:
                try:
                    rows.append(json.loads(ln))
                except Exception:
                    pass
    return rows


def round_trips(rows):
    rts = collections.OrderedDict()
    for r in rows:
        rid = r.get("rt_id")
        if not rid:
            continue
        rt = rts.setdefault(rid, {"rt_id": rid, "events": {}, "context": {}})
        name = r.get("name")
        if name == "_context":
            rt["context"] = {k: v for k, v in r.items()
                             if k not in ("rt_id", "name", "wall", "mono")}
        elif name == "speech_done" and isinstance(r.get("metrics"), dict):
            rt["metrics"] = r["metrics"]
        rt["events"][name] = {k: v for k, v in r.items()
                              if k not in ("rt_id", "name")}
        if "lane" not in rt and str(rid).split("-")[0] in ("cli", "local_llm"):
            rt["lane"] = str(rid).split("-")[0]
    return list(rts.values())


def evaluate_audible_target(rows, onset, target_median, target_max,
                            *, calibration_valid, device_validity):
    """Evaluate a group only when every counted row has a calibrated interval.

    A center estimate or an enqueue timestamp is useful diagnostic data, but
    neither is a conservative audible-latency bound.  The output-onset capture
    must also say it was calibrated and watched the sink named by the app.
    """
    upper_bounds = []
    missing = []
    for rt in rows:
        rid = rt.get("rt_id")
        sample = onset.get(rid, {})
        center = sample.get("final_ready_to_first_audible_device_s")
        low = sample.get("final_ready_to_first_audible_device_low_s")
        high = sample.get("final_ready_to_first_audible_device_high_s")
        valid_interval = (
            sample.get("device_agreement") == "measured"
            and all(isinstance(value, (int, float)) and math.isfinite(value)
                    for value in (center, low, high))
            and low <= center <= high
        )
        if valid_interval:
            upper_bounds.append(float(high))
        else:
            missing.append(rid or "<missing rt_id>")

    if missing or len(upper_bounds) != len(rows):
        return {"status": "UNPROVEN", "n": len(upper_bounds),
                "total": len(rows), "missing": missing,
                "values": upper_bounds}
    if not calibration_valid or device_validity is not True:
        return {"status": "UNPROVEN", "n": len(upper_bounds),
                "total": len(rows), "missing": [], "values": upper_bounds,
                "reason": "capture calibration or device validity is not proven"}
    if not upper_bounds:
        return {"status": "UNPROVEN", "n": 0, "total": 0,
                "missing": [], "values": []}

    median = statistics.median(upper_bounds)
    maximum = max(upper_bounds)
    return {"status": "MET" if median <= target_median and maximum <= target_max
                         else "MISSED",
            "n": len(upper_bounds), "total": len(rows),
            "missing": [], "values": upper_bounds,
            "median": round(median, 3), "max": round(maximum, 3)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--journal", default=JOURNAL)
    ap.add_argument("--lane", default="")
    ap.add_argument("--since", type=float, default=0.0,
                    help="only round trips whose first event is at/after this wall time")
    ap.add_argument("--onset", default="",
                    help="JSON from qa/output_onset.py: joins the DEVICE-measured "
                         "audible onset per round trip (supervisor round #5 item 2)")
    ap.add_argument("--target-median", type=float, default=1.5)
    ap.add_argument("--target-max", type=float, default=2.0)
    a = ap.parse_args()

    rts = [r for r in round_trips(load(a.journal)) if r.get("metrics")]
    if a.lane:
        rts = [r for r in rts if r.get("lane") == a.lane]
    if a.since:
        rts = [r for r in rts
               if min((e.get("wall") or 0) for e in r["events"].values()) >= a.since]
    if not rts:
        print("no completed round trips in the journal yet")
        return 1

    groups = collections.defaultdict(list)
    for r in rts:
        key = (r.get("lane", "?"), r["context"].get("condition", "unlabelled"))
        groups[key].append(r)

    print("## Latency evidence (measured, not inferred)\n")
    print("Metric definitions (endpoints from `heads/timing.py`):")
    for k, label in METRICS:
        print(f"  * `{k}` — {label}")
    print("\n> Endpoint honesty (supervisor round #5, item 2): the field formerly "
          "named `final_ready_to_first_audio_s` was the **enqueue** interval — the "
          "first `push-buffer` accepted by appsrc. Against the output monitor that "
          "stamp ran up to 1.207 s before the first non-silent PCM, so it is not an "
          "audible latency and is now `final_ready_to_first_audio_pushed_s`. The "
          "audible column is measured by `qa/output_onset.py` with a calibrated "
          "device capture and joined below by round trip when `--onset` is given. "
          "Archived numbers are not rewritten, only relabelled as enqueue.\n")

    onset = {}
    onset_doc = {}
    if getattr(a, "onset", "") and os.path.exists(a.onset):
        with open(a.onset, "r", encoding="utf-8") as fh:
            onset_doc = json.load(fh)
        for row in onset_doc.get("rows", []):
            onset[row.get("rt_id")] = row
    print("| # | lane | condition | stt | model wait | final→TTS req | "
          "final → enqueued | final → non-silent PCM | "
          "**final → AUDIBLE at device (center [low, high])** | enqueue → device |")
    print("|---|------|-----------|-----|------------|----------------|"
          "------------------|------------------------|"
          "--------------------------------------------------------|------------------|")
    for i, r in enumerate(rts, 1):
        m = dict(r["metrics"])
        o = onset.get(r.get("rt_id") or "", {})
        if o.get("final_ready_to_first_audible_device_s") is not None:
            m["final_ready_to_first_audible_device_s"] = \
                o["final_ready_to_first_audible_device_s"]
            m["enqueue_to_device_s"] = o.get("enqueue_to_device_s")
        g = lambda k: ("—" if m.get(k) is None else f"{m[k]:.3f}")
        mw = m.get("sent_to_final_ready_s")
        if mw is None:
            mw = m.get("request_to_final_ready_s")
        audible = g("final_ready_to_first_audible_device_s")
        if o.get("final_ready_to_first_audible_device_s") is not None:
            center = o["final_ready_to_first_audible_device_s"]
            low = o.get("final_ready_to_first_audible_device_low_s")
            high = o.get("final_ready_to_first_audible_device_high_s")
            if (isinstance(low, (int, float)) and isinstance(high, (int, float))
                    and low <= center <= high):
                audible = f"{center:.3f} [{low:.3f}, {high:.3f}]"
            else:
                audible = f"{center:.3f} [bounds unavailable]"
        print(f"| {i} | {r.get('lane','?')} | {r['context'].get('condition','—')} "
              f"| {g('speech_end_to_stt_done_s')} | "
              f"{'—' if mw is None else format(mw, '.3f')} "
              f"| {g('final_ready_to_tts_request_s')} | {g('final_ready_to_first_audio_pushed_s')} "
              f"| {g('final_ready_to_nonzero_pcm_s')} | **{audible}** "
              f"| {g('enqueue_to_device_s')} |")

    print("\n### Conditions actually in force for these samples\n")
    print("| lane | condition | n | median | max | min | voice-out | voice id | model | "
          "input device (state) | output device | silence | VAD rms |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    verdicts = []
    calibration_valid = bool(onset_doc.get("calibration", {}).get("calibrated"))
    device_validity = onset_doc.get("summary", {}).get(
        "device_validity", {}).get("valid")
    for (lane, cond), rows in sorted(groups.items()):
        evaluation = evaluate_audible_target(
            rows, onset, a.target_median, a.target_max,
            calibration_valid=calibration_valid,
            device_validity=device_validity)
        # Show a diagnostic distribution even when it cannot prove the target.
        # Never label a center-only or enqueue fallback as a conservative bound.
        complete_bounds = (evaluation["n"] == len(rows) and bool(rows)
                           and calibration_valid and device_validity is True)
        if complete_bounds:
            vals = evaluation["values"]
            basis = "device-measured upper bound"
        else:
            centers = [onset[r.get("rt_id")].get(
                "final_ready_to_first_audible_device_s")
                for r in rows if r.get("rt_id") in onset]
            centers = [v for v in centers if isinstance(v, (int, float))
                       and math.isfinite(v)]
            if centers:
                vals = centers
                basis = "center-only diagnostics; target unproven"
            else:
                vals = [v for v in (
                    r["metrics"].get("final_ready_to_first_audio_pushed_s")
                    or r["metrics"].get("final_ready_to_first_audio_s")
                    for r in rows) if v is not None]
                basis = "ENQUEUE diagnostics, NOT audible; target unproven"
        if not vals:
            vals = []
        med, mx, mn = (round(statistics.median(vals), 3), round(max(vals), 3),
                       round(min(vals), 3)) if vals else (None, None, None)
        c0 = rows[0]["context"]
        model = c0.get("model") or c0.get("agent_backend") or "—"
        is_warm = "warm" in str(cond).lower() and "cold" not in str(cond).lower()
        if is_warm:
            verdicts.append((lane, cond, evaluation))
        fmt = lambda value: "—" if value is None else f"{value:.3f}"
        print(f"| {lane} | {cond} | {len(vals)} ({basis}) | {fmt(med)} | {fmt(mx)} | {fmt(mn)} "
              f"| {c0.get('voice_out','—')} | {c0.get('voice_id','—')} | {model} "
              f"| {c0.get('input_label') or c0.get('input_device') or '—'} "
              f"({c0.get('input_state','—')}) "
              f"| {c0.get('output_device','—')} | {c0.get('silence_threshold_ms','—')} ms "
              f"| {c0.get('vad_on_rms','—')} |")

    print(f"\n### Against the original warm target "
          f"(conservative upper bound: final-ready → first audible "
          f"≤{a.target_median} s median, ≤{a.target_max} s max; warm groups only)\n")
    print("Cold and unlabelled groups remain in the diagnostic table above; "
          "the warm target is not applied to them.\n")
    for lane, cond, result in verdicts:
        if result["status"] in ("MET", "MISSED"):
            print(f"- {lane} / {cond}: n={result['n']}/{result['total']}, "
                  f"median upper bound {result['median']:.3f} s, "
                  f"max upper bound {result['max']:.3f} s → **{result['status']}**")
        else:
            missing = ", ".join(str(x) for x in result.get("missing", [])[:5])
            reason = result.get("reason") or "missing calibrated upper bound for every sample"
            if missing:
                reason += f"; incomplete rt_id(s): {missing}"
            print(f"- {lane} / {cond}: n={result['n']}/{result['total']} → "
                  f"**UNPROVEN** ({reason})")
    print("\nNotes:")
    print("- Clock: one process, one host; every event carries CLOCK_REALTIME `wall` "
          "and CLOCK_MONOTONIC `mono`; durations use `mono` so an NTP step cannot "
          "invent a negative interval. External device measurements (the browser "
          "baseline probe) compare on `wall`, same host.")
    print("- Model generation wait (`sent_to_final_ready_s`) is reported separately "
          "and is NOT counted as voice-pipeline latency.")
    print("- VAD wait (hands-free silence deadline) sits inside "
          "`speech_end_to_*` only when the segment was closed by the deadline, which "
          "the `speech_end` event's `how` field records.")
    if any(str(r["context"].get("input_state")) == "test_input" for r in rts):
        print("- INPUT WAS A LABELLED TEST INPUT (a speaker/output monitor) for the "
              "samples whose context says `input_state=test_input`: that proves the "
              "capture→STT→send→reply→TTS→mouth chain end to end, and it is NOT "
              "evidence about a human microphone. No microphone is connected on this "
              "host (the ports report nothing attached), so real human speech remains "
              "unproven and is disclosed, not assumed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
