#!/usr/bin/python3
"""Owned virtual microphone so a coding agent can test HologramChat voice alone.

Operator 2026-10-23: "virtual must work still ... I want coding agents to test
it". This creates a QA-only virtual input that is NOT a monitor of any real
playback device, speaks a sentence into it through the voice sidecar, and tears
everything down again:

  feed sink   hcqa_vmic_feed   (null sink: nothing on it reaches any speaker)
  virtual mic hcqa_vmic        (remap of the feed's monitor, classified virtual)

  virtual_mic.py up            load both modules (ids kept in the state file)
  virtual_mic.py say "TEXT"    synthesize TEXT (sidecar /speak) and play it into
                               the feed sink, i.e. into hcqa_vmic
  virtual_mic.py play WAV      play an existing clip into hcqa_vmic
  virtual_mic.py status        modules, defaults, capture streams on hcqa_vmic
  virtual_mic.py down          unload exactly this tool's modules, identified by
                               module name + unique hcqa argument (never by a saved
                               id alone)

Nothing else is touched: no profile, no card, no default is set. `up` and `down`
print the system default source/sink before and after so any change the session
manager makes on its own is visible (and reverted by `down`). With no physical
microphone plugged in, Automatic picks hcqa_vmic as its last resort; with one
plugged in, pin `input_device: "hcqa_vmic"` in an ISOLATED QA config instead.
Never point a normal operator instance at it.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

FEED = "hcqa_vmic_feed"
VMIC = "hcqa_vmic"
SIDECAR = os.environ.get("HC_SIDECAR", "http://127.0.0.1:8178")
_SIGNATURES = {("module-remap-source", f"source_name={VMIC}"),
               ("module-null-sink", f"sink_name={FEED}")}
STATE = os.path.join(os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir()),
                     "hcqa_virtual_mic.json")


def pactl(*args, check=False) -> str:
    r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10)
    if check and r.returncode:
        raise SystemExit(f"pactl {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def defaults() -> dict:
    return {"source": pactl("get-default-source"), "sink": pactl("get-default-sink")}


def captures_on_vmic() -> list[str]:
    ids = {ln.split("\t")[0]: ln.split("\t")[1] for ln in
           pactl("list", "short", "sources").splitlines() if "\t" in ln}
    vid = next((i for i, n in ids.items() if n == VMIC), None)
    return [ln for ln in pactl("list", "short", "source-outputs").splitlines()
            if vid and ln.split("\t")[1:2] == [vid]]


def _write_state(st: dict) -> None:
    with open(STATE, "w") as fh:
        json.dump(st, fh)


def up() -> dict:
    if os.path.exists(STATE):
        raise SystemExit(f"already up ({STATE}); run `down` first")
    before = defaults()
    st = {"feed_module": "", "vmic_module": "", "defaults_before": before,
          "at": time.time()}
    try:
        st["feed_module"] = pactl("load-module", "module-null-sink", f"sink_name={FEED}",
                                  "channel_map=mono", "rate=16000",
                                  "sink_properties=device.description=HC-QA-virtual-mic-feed",
                                  check=True)
        _write_state(st)          # recorded at once: `down` can always find it
        st["vmic_module"] = pactl("load-module", "module-remap-source",
                                  f"master={FEED}.monitor", f"source_name={VMIC}",
                                  "channel_map=mono",
                                  "source_properties=device.description=HC-QA-Virtual-Mic",
                                  check=True)
        _write_state(st)
    except BaseException:
        # partial setup: unload what this call loaded, never leave an orphan
        down()
        raise
    time.sleep(0.5)
    return {"up": True, "modules": [st["feed_module"], st["vmic_module"]],
            "defaults_before": before, "defaults_after": defaults()}


def play(wav: str) -> dict:
    t0 = time.time()
    subprocess.run(["paplay", f"--device={FEED}", wav], check=True, timeout=120)
    return {"played": wav, "seconds": round(time.time() - t0, 2)}


def say(text: str) -> dict:
    rq = urllib.request.Request(SIDECAR + "/speak", data=json.dumps({"text": text}).encode(),
                                headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(rq, timeout=90) as r:
        blob = r.read()
    if not blob:
        raise SystemExit("sidecar /speak returned no audio")
    fd, wav = tempfile.mkstemp(prefix="hcqa_vmic_", suffix=".wav")
    with os.fdopen(fd, "wb") as fh:
        fh.write(blob)
    try:
        return {"text": text, **play(wav)}
    finally:
        os.unlink(wav)


def down() -> dict:
    before = defaults()
    st = {}
    if os.path.exists(STATE):
        with open(STATE) as fh:
            st = json.load(fh)
    # Only a module whose OWN name and arguments identify it as this tool's is
    # unloaded. Saved ids are never trusted alone: an id from a stale state file
    # may since belong to an unrelated module (AU rework #3).
    ours = {}
    for row in pactl("list", "short", "modules").splitlines():
        r = row.split("\t")
        if len(r) < 3:
            continue
        mid, mod, args = r[0], r[1], r[2].split()
        if (mod, f"source_name={VMIC}") in _SIGNATURES and f"source_name={VMIC}" in args:
            ours[mid] = 0                  # the remap source first ...
        elif (mod, f"sink_name={FEED}") in _SIGNATURES and f"sink_name={FEED}" in args:
            ours[mid] = 1                  # ... then the feed sink it remaps
    saved = {str(st.get(k) or "") for k in ("vmic_module", "feed_module")} - {""}
    gone = []
    for mid in sorted(ours, key=lambda m: (ours[m], m)):
        pactl("unload-module", mid)
        gone.append(mid)
    if os.path.exists(STATE):
        os.unlink(STATE)
    time.sleep(0.5)
    return {"down": True, "unloaded": gone,
            "stale_saved_ids_ignored": sorted(saved - set(gone)),
            "defaults_before": before,
            "defaults_after": defaults(), "defaults_at_up": st.get("defaults_before")}


def status() -> dict:
    srcs = pactl("list", "short", "sources")
    return {"state_file": STATE if os.path.exists(STATE) else None,
            "vmic_present": any(ln.split("\t")[1:2] == [VMIC] for ln in srcs.splitlines()),
            "captures_on_vmic": captures_on_vmic(), "defaults": defaults()}


def main(argv):
    if not argv or argv[0] not in ("up", "say", "play", "status", "down"):
        print(__doc__)
        return 2
    cmd = argv[0]
    out = (up() if cmd == "up" else down() if cmd == "down" else status()
           if cmd == "status" else say(argv[1]) if cmd == "say" else play(argv[1]))
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
