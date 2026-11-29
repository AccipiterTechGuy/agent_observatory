#!/usr/bin/env python3
"""FRESH browser baseline for the HologramChat voice loop (card §4).

HISTORICAL (2026-10-30): the page this drives — the browser HologramChat at
`/talk?mode=web` — was RETIRED (train 2026-10-30_0001); `/talk?mode=web` now renders
the desktop activation page, so this script can no longer reproduce its baseline. It
stays as the recorded method behind the desktop timing comparisons in
docs/train/desktop_head_completion_2026-10/, and because heads/tests pin its pure
helpers (fake-audio Chrome argv, the latest_reply receipt hook).

WHY THIS VERSION EXISTS. The first attempts faked the microphone from JavaScript
(a `getUserMedia`/`MediaRecorder` override) and always produced `marks: {}`
while a capture stream really did open — because the live voice-IN path is
`getUserMedia` → PCM streamed to the sidecar over a **websocket**, not the
`MediaRecorder` object my hook replaced (AU rounds #1-#4). So this version fakes
the microphone where the card allows it and where the page cannot tell:
**Chrome's own fake-audio-file capture device**, fed with the same
sidecar-synthesised utterance the desktop samples used.

What stays real (nothing above the sound card is stubbed):
  * the REAL running page `GET /talk?mode=web` and its REAL `voice.js`;
  * the REAL voice-IN control, pressed with a TRUSTED CDP mouse event;
  * the REAL sidecar transcription over the page's own websocket;
  * the REAL guarded send to a REAL agent pane (server-side approval guards);
  * the REAL reply, observed through the page's own fetch of
    `GET /api/session_log/<pane>/latest_reply` (a cloned response is inspected
    and the original response is returned unchanged). The page's fresh settled
    turn/hash receipt is the browser final-ready endpoint; a separate Python
    poll is retained only as an external detection check;
  * the REAL browser speech synthesis, whose first AUDIBLE moment is measured at
    the output device by a synchronized monitor capture on the same host clock.

Per sample: press → (page records + sends) → committed turn + complete reply
(t_final_ready) → first audible at the device, giving
`final_ready_to_first_audible_s` — the card's quantity, comparable with the
desktop journal's `final_ready_to_first_audio_s`.

DISCLOSED differences: the capture device is Chrome's fake-file input (a real
recording of the same utterance) rather than a human voice, and the audible
onset is read from the sink's monitor (a diagnostic capture of the same output
device used by the desktop path). Production audio settings are untouched; the
browser plays through the operator's current default sink. Chrome runs in its
own `--user-data-dir`, never the operator's logged-in profile.

Usage:
    DISPLAY=:0 /usr/bin/python3 heads/qa/browser_baseline.py \
        --pane <pane_id> --samples 3 --headed

Prereqs: google-chrome, ffmpeg, python websocket-client, Observatory + voice
sidecar up, and NO heads instance holding a capture (stop it first: both
would hear the same speaker output).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request

try:
    from websocket import create_connection          # websocket-client
except Exception:
    create_connection = None

OBS = os.environ.get("OBSERVATORY_URL", "http://127.0.0.1:8131")
SIDECAR = os.environ.get("STT_SIDECAR_URL", "http://127.0.0.1:8178")
RATE, CH = 48000, 2          # what Chrome's fake capture file expects

UTTERANCES = [
    "What is twelve plus thirty? Answer in one short spoken sentence.",
    "Name the planet fourth from the sun in one short spoken sentence.",
    "How many sides does a triangle have? One short spoken sentence.",
    "Say the capital of France in one short spoken sentence.",
    "What is seven times eleven? One short spoken sentence.",
    "Name a primary colour in one short spoken sentence.",
]


# ----------------------------------------------------------------------- http
def get_json(url: str, timeout: float = 12.0):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "{}")


def post_bytes(url: str, payload: dict, timeout: float = 180.0) -> bytes:
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# --------------------------------------------------------------- wav helpers
def synth_fake_mic_wav(text: str, out_path: str, tail_silence: float = 5.0) -> float:
    """The same speech the desktop battery played, as the 48k/stereo/s16 file
    Chrome serves as its microphone. Returns the VOICED length in seconds (the
    trailing silence is what lets the page's own deadline end the turn)."""
    tmp = out_path + ".say.wav"
    open(tmp, "wb").write(post_bytes(SIDECAR + "/speak", {"text": text}))
    padded = out_path + ".pad.wav"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", tmp,
                    "-af", f"apad=pad_dur={tail_silence}", "-ar", str(RATE),
                    "-ac", str(CH), "-sample_fmt", "s16", padded],
                   check=True, timeout=180)
    os.replace(padded, out_path)
    import wave
    with wave.open(out_path, "rb") as w:
        total = w.getnframes() / float(w.getframerate())
    try:
        os.unlink(tmp)
    except OSError:
        pass
    return max(0.2, total - tail_silence)


def first_loud_after(wav_path: str, started_wall: float, after_wall: float,
                     threshold: float = 0.02):
    """Wall clock of the first sample above `threshold` at/after `after_wall`."""
    import wave
    try:
        with wave.open(wav_path, "rb") as w:
            r, nch = w.getframerate(), w.getnchannels()
            raw = w.readframes(w.getnframes())
    except Exception:
        return None
    try:
        samples = memoryview(raw).cast("h")
    except TypeError:
        return None
    n = len(samples)
    if n <= 0:
        return None
    win = max(1, int(r * 0.03))
    i = 0
    while (i + win) * nch <= n:
        acc = 0
        base = i * nch
        for j in range(base, base + win * nch, nch):
            v = samples[j]
            acc += v * v
        rms = math.sqrt(acc / win) / 32768.0
        wall = started_wall + (i / float(r))
        if rms >= threshold and wall >= after_wall - 0.06:
            return round(wall, 4)
        i += win
    return None


class DeviceOnsetProbe:
    """Records the sink's monitor and reports when sound was really audible.

    SU round #5 item 2c: the capture's wall-clock origin used to be the Popen
    time, which is only an upper bound - GStreamer/PipeWire need time to spin up,
    so every browser "first audible" number carried an unmeasured offset (in the
    wrong, flattering, direction). The origin is now MEASURED: a burst of known
    wall time is played on the same device at capture start and detected in the
    same recording, so stream_start_wall = burst_wall - detected_offset, and the
    residual uncertainty (burst length + one analysis window) travels with the
    number. Shared with the desktop instrument (qa/onset_probe.py) so both sides
    of the comparison use one method on one device.
    """

    def __init__(self, sink: str, evidence_dir: str = ""):
        self.sink = sink
        self.evidence_dir = evidence_dir
        self.mon = None
        self.calibration: dict = {}
        self.started = 0.0

    def start(self, out_wav: str, seconds: int = 60) -> float:
        from onset_probe import CalibratedMonitor
        out_dir = (self.evidence_dir
                   or os.path.dirname(os.path.abspath(out_wav)) or None)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        self.mon = CalibratedMonitor(self.sink, out_dir=out_dir)             if self.sink else None
        if self.mon is None:
            self.started = time.time()
            return self.started
        self.mon.start(max_s=int(seconds) + 60)
        self.calibration = self.mon.calibrate(sink_for_playback=self.sink)
        self.started = float(self.calibration.get("stream_start_wall")
                             or time.time())
        return self.started

    def stop_find(self, out_wav: str, after_wall: float, threshold: float = 0.02):
        """Calibrated onset interval at/after ``after_wall``, or None."""
        if self.mon is None:
            return None
        onset = None
        try:
            onset = self.mon.onset_after_interval(after_wall)
        except Exception:
            onset = None
        self.mon.stop()
        return onset

    @property
    def calibrated(self) -> bool:
        return bool(self.calibration.get("calibrated"))


# ------------------------------------------------------------------- CDP glue
def cdp(ws, mid, method, params=None):
    ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
    while True:
        msg = json.loads(ws.recv())
        if msg.get("id") == mid:
            if msg.get("error"):
                return {"__error": str(msg["error"].get("message"))}
            return msg.get("result", {})


def ev(ws, mid, expr):
    r = cdp(ws, mid, "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True})
    return (r.get("result") or {}).get("value")


def trusted_click(ws, mid, selector: str, hold_ms: int = 250):
    """Press a page control with TRUSTED input events at its own bounding box."""
    box = ev(ws, mid, "(function(){var e=document.querySelector("
                      + json.dumps(selector) + ");if(!e) return null;"
                      "e.scrollIntoView(true);var r=e.getBoundingClientRect();"
                      "return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2,"
                      "w:r.width,h:r.height,disabled:!!e.disabled,"
                      "pressed:e.getAttribute('aria-pressed'),"
                      "title:String(e.title).slice(0,60)});})()")
    if not box:
        return {"ok": False, "error": f"{selector} not found"}
    info = json.loads(box)
    if not info.get("w"):
        return {"ok": False, "error": f"{selector} zero size", "info": info}
    x, y = info["x"], info["y"]
    cdp(ws, mid + 1, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    press_wall = time.time()
    cdp(ws, mid + 2, "Input.dispatchMouseEvent",
        {"type": "mousePressed", "x": x, "y": y, "button": "left",
         "clickCount": 1, "buttons": 1})
    time.sleep(hold_ms / 1000.0)
    cdp(ws, mid + 3, "Input.dispatchMouseEvent",
        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1})
    after = ev(ws, mid + 4, "(function(){var e=document.querySelector("
               + json.dumps(selector) + ");return e?(String(e.className)+'/'"
               "+String(e.getAttribute('aria-pressed'))):'gone';})()")
    return {"ok": True, "at": [x, y], "info": info, "after": after,
            "press_wall": press_wall, "release_wall": time.time()}


def reply_receipt_hook_script(pane: str) -> str:
    """Read-only clone observer for the page's own latest-reply fetches."""
    return """(function(){
      if (window.__qaReplyReceiptHookInstalled) return;
      window.__qaReplyReceiptHookInstalled = true;
      window.__qaLatestReplyReceipts = [];
      window.__qaReplyReceiptIdentity = '';
      window.__qaReplyReceiptStableReads = 0;
      var originalFetch = window.fetch;
      var expectedPane = """ + json.dumps(str(pane)) + """;
      window.fetch = function(input, init) {
        var requestUrl = (typeof input === 'string') ? input : (input && input.url) || '';
        var responsePromise = originalFetch.apply(this, arguments);
        return responsePromise.then(function(response) {
          try {
            var path = new URL(requestUrl, location.href).pathname;
            var expected = '/api/session_log/' + encodeURIComponent(expectedPane) + '/latest_reply';
            if (path === expected) {
              var receivedWall = Date.now() / 1000;
              var copy = response.clone();
              copy.json().then(function(d) {
                var turn = d && d.turn != null ? String(d.turn) : '';
                var hash = d && d.hash != null ? String(d.hash) : '';
                var role = d && d.role != null ? String(d.role) : '';
                var complete = !!(d && d.complete === true);
                var final = d && typeof d.final === 'boolean' ? d.final : null;
                var eligible = complete && role === 'assistant' && !!hash && !!d.text;
                var identity = turn + '|' + hash;
                if (eligible) {
                  if (identity === window.__qaReplyReceiptIdentity)
                    window.__qaReplyReceiptStableReads++;
                  else {
                    window.__qaReplyReceiptIdentity = identity;
                    window.__qaReplyReceiptStableReads = 1;
                  }
                } else {
                  window.__qaReplyReceiptIdentity = '';
                  window.__qaReplyReceiptStableReads = 0;
                }
                window.__qaLatestReplyReceipts.push({
                  wall: receivedWall,
                  url: path,
                  status: response.status,
                  turn: turn,
                  hash: hash,
                  complete: complete,
                  final: final,
                  role: role,
                  stable_reads: window.__qaReplyReceiptStableReads,
                  settled: eligible && (final === true ||
                    window.__qaReplyReceiptStableReads >= 2)
                });
                if (window.__qaLatestReplyReceipts.length > 256)
                  window.__qaLatestReplyReceipts.shift();
              }).catch(function() {});
            }
          } catch (e) { /* measurement only; preserve the page response */ }
          return response;
        });
      };
    })();"""


def install_reply_receipt_hook(ws, mid: int, pane: str):
    """Install before navigation; responses are cloned, observed, and returned untouched."""
    return cdp(ws, mid, "Page.addScriptToEvaluateOnNewDocument",
               {"source": reply_receipt_hook_script(pane)})


def browser_receipts(ws, mid: int) -> list[dict]:
    raw = ev(ws, mid, "JSON.stringify(window.__qaLatestReplyReceipts||[])")
    try:
        parsed = json.loads(raw or "[]")
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def fresh_committed_reply(reply: dict, base_turn: str, base_hash: str) -> bool:
    """The latest_reply identity is fresh when either turn or text hash changes.

    The turn is essential for repeated-identical answers; the hash still catches
    a final edit to a reply whose provider keeps the same turn identifier.
    """
    turn = str((reply or {}).get("turn") or "")
    hashed = str((reply or {}).get("hash") or "")
    return bool((reply or {}).get("text") and (reply or {}).get("role") == "assistant"
                and (reply or {}).get("complete") is True and turn and hashed
                and (turn != base_turn or hashed != base_hash))


def matching_browser_final_receipt(receipts: list[dict], reply: dict,
                                   base_turn: str, base_hash: str,
                                   press_wall: float = 0.0) -> dict | None:
    """Find the page's fresh receipt for this exact committed final identity."""
    turn = str((reply or {}).get("turn") or "")
    hashed = str((reply or {}).get("hash") or "")
    if not turn or not hashed or (turn == base_turn and hashed == base_hash):
        return None
    matches = [r for r in (receipts or []) if isinstance(r, dict)
               and str(r.get("turn") or "") == turn
               and str(r.get("hash") or "") == hashed
               and r.get("complete") is True and r.get("settled") is True
               and r.get("role") == "assistant"
               and float(r.get("wall") or 0.0) >= float(press_wall or 0.0)]
    return min(matches, key=lambda r: float(r.get("wall") or 1e99)) if matches else None


# --------------------------------------------------------------------- chrome
def launch_chrome(tmp: str, fake_wav: str, port: int, headed: bool,
                  extra: list[str]):
    exe = next((c for c in ("google-chrome", "chromium", "chromium-browser")
                if shutil.which(c)), None)
    if not exe:
        raise SystemExit("no chrome/chromium found")
    args = [exe, "--no-sandbox", f"--remote-debugging-port={port}",
            f"--user-data-dir={os.path.join(tmp, 'profile')}",
            "--remote-allow-origins=*", "--no-first-run",
            "--no-default-browser-check", "--disable-features=Translate",
            "--autoplay-policy=no-user-gesture-required",
            # ONLY the microphone hardware is faked, with a real recording of the
            # same utterance the desktop samples spoke:
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            # Chrome loops this file by default. One sample must contain one
            # utterance; otherwise later repetitions hold the mic gate open,
            # delay TTS and create extra real turns in the comparison.
            f"--use-file-for-fake-audio-capture={fake_wav}%noloop"]
    if not headed:
        args.append("--headless=new")
    else:
        args += ["--window-position=20,60", "--window-size=1200,940"]
    args += list(extra) + ["about:blank"]
    return subprocess.Popen(args, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def attach(port: int, tries: int = 100):
    for _ in range(tries):
        try:
            tabs = json.load(urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json", timeout=2))
            url = next((t["webSocketDebuggerUrl"] for t in tabs
                        if t.get("type") == "page"), None)
            if url:
                return create_connection(url, max_size=None)
        except Exception:
            time.sleep(0.3)
    return None


def page_state(ws, mid, mic_sel: str, toggle_sel: str):
    return ev(ws, mid, "(function(){var m=document.querySelector("
            + json.dumps(mic_sel) + ");var t=document.querySelector("
            + json.dumps(toggle_sel) + ");return JSON.stringify({"
              "title:document.title, url:location.href,"
              "mic:!!m, micDisabled:m?!!m.disabled:null,"
              "toggle:!!t, togglePressed:t?t.getAttribute('aria-pressed'):null,"
              "tts:!!(window.speechSynthesis)});})()")


# ----------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pane", required=True, help="agent pane the browser talks to")
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--port", type=int, default=9446)
    ap.add_argument("--sink", default="")
    ap.add_argument("--headed", action="store_true",
                    help="real Chrome window (needed for audible output)")
    ap.add_argument("--mic-selector", default="#talk-mic")
    ap.add_argument("--toggle-selector", default="#talk-mic-toggle")
    ap.add_argument("--mode", default="channel", choices=["channel", "hold"],
                    help="channel = hands-free toggle (records on its own); "
                         "hold = press and hold the mic button")
    ap.add_argument("--wait-reply", type=float, default=150.0)
    ap.add_argument("--chrome-arg", action="append", default=[])
    ap.add_argument("--out", default=os.path.expanduser(
        "~/.hermes/cache/scratch/browser_baseline.jsonl"))
    a = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    monitor_evidence = os.path.splitext(os.path.abspath(a.out))[0] + "_monitor"
    if create_connection is None:
        print("python websocket-client is required", file=sys.stderr)
        return 2
    if subprocess.run(["bash", "-c", "pgrep -f '[m] heads'"],
                      capture_output=True, text=True).stdout.strip():
        print("stop the desktop Head Station first (it would capture the same "
              "speaker output)", file=sys.stderr)
        return 2

    sink = a.sink or subprocess.run(["pactl", "get-default-sink"],
                                    capture_output=True,
                                    text=True).stdout.strip()
    tmp = tempfile.mkdtemp(prefix="holo-baseline-")
    results: list[dict] = []
    proc = ws = None
    try:
        # ---- the pane's current reply: every sample must CHANGE this identity
        print("pane identity is re-read at each press (a stale baseline would"
              " accept an old reply)")
        base_turn = base_hash = ""

        for i in range(a.samples):
            utter = UTTERANCES[i % len(UTTERANCES)]
            fake = os.path.join(tmp, f"mic{i}.wav")
            voiced = synth_fake_mic_wav(utter, fake)
            print(f"[{i + 1}] fake mic: {voiced:.2f}s voiced + 5s silence "
                  f"| {utter[:48]}...")
            # one browser process per sample: Chrome plays the fake-capture file
            # once per capture start, and a fresh profile keeps samples independent
            proc, ws = None, None
            port = a.port + i
            proc = launch_chrome(os.path.join(tmp, f"run{i}"), fake, port,
                                 a.headed, a.chrome_arg)
            ws = attach(port)
            if ws is None:
                print("could not attach to Chrome", file=sys.stderr)
                return 2
            cdp(ws, 1, "Page.enable")
            cdp(ws, 2, "Runtime.enable")
            install_reply_receipt_hook(ws, 3, a.pane)
            cdp(ws, 4, "Page.navigate",
                {"url": f"{OBS}/talk?mode=web&pane={a.pane}"})
            time.sleep(8.0)
            # The page needs a session chosen through ITS OWN selector before it
            # accepts voice-in; the ?pane= hint is not honoured by talk.html, and
            # pressing the toggle with no session does nothing (aria-pressed
            # stays null) — exactly what the first runs of this harness showed.
            chosen = ev(ws, 11, "(function(){var sel=document.getElementById("
                                "'talk-target')||document.querySelector('select');"
                                "if(!sel) return 'no-selector';"
                                "var want=" + json.dumps(a.pane) + ";"
                                "var hit=null;Array.prototype.forEach.call(sel.options,"
                                "function(o){var v=String(o.value||'');"
                                "if(!hit && (v===want || String(o.textContent)"
                                ".indexOf(want)>=0)) hit=v;});"
                                "if(!hit) return 'pane-not-offered:'+(sel.options?"
                                "sel.options.length:0);"
                                "sel.value=hit;sel.dispatchEvent(new "
                                "Event('change',{bubbles:true}));return 'chosen:'+hit;})()")
            time.sleep(2.5)
            # A fresh profile may start with the page's 🔊 Voice-out toggle OFF,
            # in which case the reply is never spoken and there is no audible
            # onset to measure. Make sure it is ON before the run.
            tts_on = ev(ws, 12, r"""(function(){
              var b = document.getElementById('talk-tts');
              if (!b) return 'no-tts-button';
              function on(){
                return /(^|\s)on(\s|$)/.test(String(b.className)) ||
                       String(b.getAttribute('aria-pressed')) === 'true';
              }
              var before = String(b.className), tries = [];
              for (var k = 0; k < 3 && !on(); k++) { b.click(); tries.push(String(b.className)); }
              return JSON.stringify({nowOn: on(), before: before,
                                     after: String(b.className), tries: tries});
            })()""")
            time.sleep(1.0)
            print("   session:", chosen, "| voice-out:", tts_on)
            print("   page:", page_state(ws, 9, a.mic_selector, a.toggle_selector))

            probe = DeviceOnsetProbe(sink, evidence_dir=os.path.join(
                monitor_evidence, f"sample-{i + 1}"))
            wav = os.path.join(tmp, f"onset{i}.wav")
            started = probe.start(wav, seconds=int(a.wait_reply + 45))
            time.sleep(0.8)
            # Match the exact endpoint identity immediately before the trusted
            # click. A failed baseline is fail-closed; otherwise an old
            # committed reply could be mistaken for the answer to this sample.
            try:
                _, pre = get_json(f"{OBS}/api/session_log/{a.pane}/latest_reply")
                base_turn = str((pre or {}).get("turn") or "")
                base_hash = str((pre or {}).get("hash") or "")
            except Exception as e:
                probe.stop_find(wav, started + 9999)
                print(f"could not read pre-press latest_reply baseline: {e}",
                      file=sys.stderr)
                return 2
            sel = a.toggle_selector if a.mode == "channel" else a.mic_selector
            hold = 250 if a.mode == "channel" else 4200
            press = trusted_click(ws, 40 + i * 10, sel, hold_ms=hold)
            t_press = float(press.get("press_wall") or time.time())
            print(f"[{i + 1}] press {sel}: {json.dumps(press)[:190]}")

            t_final, external_final_wall, browser_final, new, poll_err = (
                None, None, None, {}, "")
            deadline = time.time() + a.wait_reply
            while time.time() < deadline:
                try:
                    st, d = get_json(f"{OBS}/api/session_log/{a.pane}/latest_reply")
                    if st == 200 and fresh_committed_reply(d, base_turn, base_hash):
                        pat = d.get("prompt_at")
                        if pat is not None and float(pat) < t_press - 1.0:
                            d = None           # an OLDER turn: not our answer
                        if d is not None:
                            new = d
                            if external_final_wall is None:
                                external_final_wall = time.time()
                except Exception as e:
                    poll_err = f"{type(e).__name__}: {str(e)[:90]}"
                if new:
                    browser_final = matching_browser_final_receipt(
                        browser_receipts(ws, 1500 + i), new, base_turn,
                        base_hash, press_wall=t_press)
                    if browser_final:
                        t_final = float(browser_final["wall"])
                        break
                time.sleep(0.4)

            t_speaking = audio_playing = None
            if t_final:
                # Observe the BROWSER'S OWN state (no JS override): the first
                # moment speechSynthesis is actually speaking after the reply
                # became ready is the client-visible "voice started" mark, and
                # it is independent of whether the device probe recorded.
                end = time.time() + 45
                # The BROWSER's reply voice is the HoloVoice channel: an <audio>
                # element playing the sidecar's kokoro WAV (app.js:5049-5055).
                # speechSynthesis is only a fallback that cannot be tapped
                # (app.js:5654), so polling it alone missed the real playback —
                # that is why browser_speaking stayed null while the device was
                # in fact being driven. Watch BOTH, and keep the device probe as
                # the authority for "audible".
                while time.time() < end:
                    st = ev(ws, 1200 + int(time.time() % 100),
                            "JSON.stringify({neural:(window.HoloVoice?"
                            "HoloVoice.channel('agent').envelope():null),"
                            "ss:(window.speechSynthesis?"
                            "(speechSynthesis.speaking||speechSynthesis.pending)"
                            ":false), audio:(function(){var a="
                            "document.querySelectorAll('audio'),i,r=[];"
                            "for(i=0;i<a.length;i++)r.push([a[i].currentTime,"
                            "a[i].paused,a[i].src?1:0]);return r;})()})")
                    try:
                        d = json.loads(st or "{}")
                    except Exception:
                        d = {}
                    # HoloVoice uses Web Audio, so there need not be an <audio>
                    # element. Its real analyser envelope proves playback and
                    # avoids waiting 45 s after already completed speech.
                    if float(d.get("neural") or 0) > 0.01 and audio_playing is None:
                        audio_playing = time.time()
                    if d.get("ss") and t_speaking is None:
                        t_speaking = time.time()
                    for cur, paused, _has in (d.get("audio") or []):
                        if cur and not paused and audio_playing is None:
                            audio_playing = time.time()
                    if (t_speaking or audio_playing):
                        break
                    time.sleep(0.15)
                time.sleep(6.0)
                onset = probe.stop_find(wav, t_final - 1.0)
            else:
                probe.stop_find(wav, started + 9999)
                onset = None
            audible = onset.get("center_wall") if onset else None
            if a.mode == "channel":          # close the hands-free channel
                trusted_click(ws, 700 + i * 10, a.toggle_selector, hold_ms=200)
                time.sleep(1.2)

            row = {
                "n": i + 1, "mode": a.mode, "pane": a.pane, "sink": sink,
                "utterance": utter,
                "voiced_s": round(voiced, 2),
                "pressed": press.get("ok"), "press_control_after": press.get("after"),
                "session_choice": chosen, "voice_out_toggle": tts_on,
                "press_wall": round(t_press, 3),
                "speech_end_est_wall": round(t_press + voiced, 3),
                "final_ready_wall": round(t_final, 3) if t_final else None,
                "final_ready_source": "page latest_reply receipt; final=true or complete assistant identity stable twice",
                "external_latest_reply_detection_wall": (
                    round(external_final_wall, 3) if external_final_wall else None),
                "baseline_reply_identity": {"turn": base_turn, "hash": base_hash},
                "browser_final_receipt": browser_final,
                "browser_fetch_receipts": browser_receipts(ws, 1501 + i),
                "first_audible_wall": audible,
                "first_audible_wall_low": onset.get("low_wall") if onset else None,
                "first_audible_wall_high": onset.get("high_wall") if onset else None,
                "onset_uncertainty_s": onset.get("uncertainty_s") if onset else None,
                "final_ready_to_first_audible_low_s": (
                    onset["low_wall"] - t_final if onset and t_final else None),
                "final_ready_to_first_audible_high_s": (
                    onset["high_wall"] - t_final if onset and t_final else None),
                "raw_monitor_wav": probe.mon.wav if probe.mon else None,
                "calibration": probe.calibration,
                "browser_speaking_wall": round(t_speaking, 3) if t_speaking else None,
                "browser_audio_playing_wall": (round(audio_playing, 3)
                                               if audio_playing else None),
                "final_ready_to_browser_audio_s": round(audio_playing - t_final, 3)
                                                   if (audio_playing and t_final) else None,
                "final_ready_to_browser_speaking_s": round(t_speaking - t_final, 3)
                                                     if (t_speaking and t_final) else None,
                "reply_turn": str(new.get("turn") or "")[:56],
                "reply_hash": str(new.get("hash") or "")[:16],
                "reply_agent": str(new.get("source") or ""),
                "reply_source": str(new.get("reply_source") or ""),
                "reply_chars": len(new.get("text") or ""),
                "reply_text": (new.get("text") or "")[:180],
                "model_wait_s": round(t_final - (t_press + voiced), 3)
                                if t_final else None,
                "final_ready_to_first_audible_s": round(audible - t_final, 3)
                                                  if (audible and t_final) else None,
                "poll_err": poll_err,
                "page_state_after": page_state(ws, 900 + i, a.mic_selector,
                                               a.toggle_selector),
                "clock": "host CLOCK_REALTIME, same machine/clock as the desktop "
                         "journal; onset read from the sink monitor capture",
                "fake": "Chrome --use-file-for-fake-audio-capture only (mic "
                        "hardware); transcript/send/reply/TTS all real",
            }
            results.append(row)
            with open(a.out, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
            print(json.dumps(row)[:340])
            base_turn = str(new.get("turn") or base_turn)
            base_hash = str(new.get("hash") or base_hash)
            try:
                ws.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            ws, proc = None, None
            time.sleep(1.5)

        vals = [r["final_ready_to_first_audible_s"] for r in results
                if r.get("final_ready_to_first_audible_s") is not None]
        conservative = [r["final_ready_to_first_audible_high_s"] for r in results
                        if r.get("final_ready_to_first_audible_high_s") is not None]
        summary = {"samples": len(results), "measured_first_audible": len(vals),
                   "pane": a.pane, "sink": sink, "mode": a.mode,
                   "raw_monitor_root": monitor_evidence,
                   "acceptance_uses": "conservative onset upper interval bound",
                   "final_ready_to_first_audible_high_s": {
                       "median": round(statistics.median(conservative), 3)
                                if conservative else None,
                       "max": round(max(conservative), 3) if conservative else None,
                       "min": round(min(conservative), 3) if conservative else None,
                       "values": conservative},
                   "page": f"{OBS}/talk?mode=web",
                   "final_ready_to_first_audible_s": {
                       "median": round(statistics.median(vals), 3) if vals else None,
                       "max": round(max(vals), 3) if vals else None,
                       "min": round(min(vals), 3) if vals else None,
                       "values": vals}}
        with open(a.out, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"_summary": summary}) + "\n")
        print(json.dumps(summary, indent=1))
        return 0 if vals else 1
    finally:
        try:
            if ws:
                ws.close()
        except Exception:
            pass
        try:
            if proc:
                proc.terminate()
                proc.wait(timeout=10)
        except Exception:
            try:
                if proc:
                    proc.kill()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
