"""Lab HTTP wrapper around the transcription pipeline (STDLIB ONLY).

A minimal, single-user, localhost-only HTTP server so a "lab" UI (or a plain
browser) can do paste-URL -> transcript manually. It reuses the exact same
pipeline as the CLI (`cli.process_one`) but, critically, only ever targets the
LAB LLM for summaries:

  * LAB  LLM (summaries)  ->  http://127.0.0.1:8090/v1   (override VTT_LAB_LLM_URL)
  * COOK LLM             ->  http://127.0.0.1:8080/v1    NEVER touched by this server

We deliberately do NOT call vtt.summarize.find_llm(), because that probes the
cook's :8080 (and Ollama :11434) as a fallback. Here, a summary is written only
when the lab is up; otherwise it is silently skipped.

Run:  python -m vtt.server   (or the `vtt-server` console script)
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import asr
from .cli import build_parser, process_one
from .nemotron import NemotronUnavailable
from .parakeet import ParakeetUnavailable
from .request_guard import request_refusal
from .util import OUTROOT, log
from .writers import rebuild_index

# OpenAI-compatible /v1 base of the LAB llama-server. Only up when the user
# starts the lab; we tolerate it being down. NEVER the cook's :8080.
LAB_LLM_BASE = os.environ.get("VTT_LAB_LLM_URL", "http://127.0.0.1:8090/v1")

# Loopback request guard (audit 2026-11-14, item 4): Host must be loopback, a POST's Origin (when
# present) must be this server's own page, and POST bodies must be JSON — see vtt/request_guard.py.

# Sent on every response. The page is self-contained (inline CSS + JS, same-origin fetches only),
# so its CSP can forbid everything else; nothing here may be framed.
_COMMON_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)
_PAGE_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
             "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
             "frame-ancestors 'none'")
_DATA_CSP = "default-src 'none'; frame-ancestors 'none'; sandbox"


# A guard so a single-user lab doesn't kick off overlapping transcriptions of
# the same machine's ASR model (which would fight for CPU/RAM). /health and
# the page stay responsive regardless (ThreadingHTTPServer), but /transcribe is
# serialized.
_TRANSCRIBE_LOCK = threading.Lock()


def _lab_llm():
    """Return (LAB_LLM_BASE, model_id) if the lab LLM is reachable and lists a
    model, else None. Probes ONLY the lab — never the cook's :8080."""
    base = LAB_LLM_BASE.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/models", timeout=3) as r:
            data = json.loads(r.read().decode())
        models = [m.get("id") for m in data.get("data", []) if m.get("id")]
        if models:
            return base, models[0]
    except Exception:
        pass
    return None


def _args_for(req: dict):
    """Build a COMPLETE, default-correct args namespace for one request.

    Start from `build_parser().parse_args([url])` so EVERY attribute the
    pipeline reads off `args` is present with its real CLI default (no manual
    namespace -> no default drift). Then override only the small safe subset the
    lab UI exposes. Everything else (video/keep_audio/ocr/diarize/comments/…)
    stays at its safe default (off)."""
    url = req["url"]
    args = build_parser().parse_args([url])

    # --- safe overrides from the request (all optional) ---
    if req.get("engine"):
        args.engine = str(req["engine"])
    if req.get("language") is not None:
        # "" / null both mean auto mode. A code is REQUESTED/ASSERTED metadata,
        # never model-detected or enforced (Parakeet v3 detects internally and
        # cannot force or report a language); a code outside v3's 25-language
        # set is refused with HTTP 400 BEFORE any download or decode.
        lang = str(req["language"]).strip()
        args.language = lang or None

    args.captions_first = bool(req.get("captions_first", False))
    args.word_timestamps = bool(req.get("word_timestamps", False))
    args.no_summary = bool(req.get("no_summary", False))
    # Default True so re-running a URL refreshes its folder instead of silently
    # skipping (the lab is a manual, re-run-friendly tool).
    args.force = bool(req.get("force", True))

    # Mirror the CLI's post-parse rule (karaoke is optional; default off).
    if getattr(args, "karaoke", False):
        args.word_timestamps = True
    return args


def _read_text(p: Path) -> str | None:
    try:
        return p.read_text(encoding="utf-8")
    except Exception:
        return None


def _read_json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _transcribe(req: dict) -> dict:
    """Run the pipeline for one request and assemble the JSON-able result.

    Never crashes the server: every error becomes {"ok": False, "error": ...}.
    Errors the service can NAME get an honest HTTP status via the internal
    "http_status" key (popped by the handler, never sent in the body):
    a request this install cannot serve (translation, unknown engine,
    unsupported language) -> 400; the engine itself can't run -> 503.
    Anything else keeps the legacy fail-soft HTTP 200 + ok:false shape."""
    url = (req.get("url") or "").strip()
    if not url:
        return {"ok": False, "error": "no url given"}
    if req.get("translate"):
        return {"ok": False, "http_status": 400,
                "error": "translation is no longer supported (the Whisper engine "
                         "was removed 2026-07-16; parakeet/nemotron transcribe only)"}

    try:
        args = _args_for({**req, "url": url})
    except SystemExit as exc:           # argparse rejecting a bad value
        return {"ok": False, "error": f"bad request: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"bad request: {exc}"}

    try:
        # Unknown engine / task / unsupported language -> honest 400 BEFORE any
        # download or model load (the VTT-3 contract: an out-of-set forced
        # language must never reach a decode it would silently mis-transcribe).
        asr.check_request(args)
    except asr.ASRRequestError as exc:
        return {"ok": False, "error": str(exc), "http_status": 400}

    # Summaries target ONLY the lab; skipped if it's down or --no-summary.
    llm = None if args.no_summary else _lab_llm()

    OUTROOT.mkdir(parents=True, exist_ok=True)
    with _TRANSCRIBE_LOCK:
        try:
            r = process_one(url, args, llm)
        except SystemExit:
            raise
        except asr.ASRRequestError as exc:
            # e.g. unsupported language, decided at transcribe() time
            log(f"server: unsupported request for {url}: {exc}")
            return {"ok": False, "error": str(exc), "http_status": 400}
        except (ParakeetUnavailable, NemotronUnavailable) as exc:
            # The selected engine can't run here — an honest 503 with the real
            # reason, NOT a fallback to another engine.
            log(f"server: engine unavailable for {url}: {exc}")
            return {"ok": False, "error": str(exc), "http_status": 503}
        except Exception as exc:
            log(f"server: transcription error on {url}: {exc}")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    if r is None:
        return {"ok": False, "error": "transcription produced no output "
                                      "(download/probe failed or file not found)"}

    vdir = Path(r["vdir"])
    skipped = bool(r.get("skipped"))
    if not skipped:
        try:
            rebuild_index()
        except Exception as exc:
            log(f"server: rebuild_index failed: {exc}")

    files = sorted(p.name for p in vdir.iterdir()) if vdir.is_dir() else []
    try:
        folder = str(vdir.relative_to(OUTROOT))
    except Exception:
        folder = str(vdir)

    return {
        "ok": True,
        "skipped": skipped,
        "folder": folder,
        "transcript": _read_text(vdir / "transcript.txt"),
        "summary": _read_text(vdir / "summary.txt"),
        "meta": _read_json(vdir / "meta.json"),
        "files": files,
    }


def _warm(req: dict) -> dict:
    """Pre-load the ASR model for ``req["engine"]`` without transcribing anything.

    Lets a client (the HoloChat STT sidecar) flag an engine switch and pay the
    cold model-load cost AHEAD of the user's first real utterance, instead of
    during it. Shares ``_TRANSCRIBE_LOCK`` with /transcribe so a warm-up and a
    real transcription for the same engine never race the model cache
    concurrently — a real request that lands mid-warm just waits for the
    (one-time) load instead of paying it twice. Fail-soft: always returns a
    JSON-able dict, never raises."""
    engine = str(req.get("engine") or "parakeet").lower()
    args = build_parser().parse_args([])
    args.engine = engine
    if req.get("nemotron_model_dir"):
        args.nemotron_model_dir = str(req["nemotron_model_dir"])
    if req.get("parakeet_model_dir"):
        args.parakeet_model_dir = str(req["parakeet_model_dir"])
    with _TRANSCRIBE_LOCK:
        try:
            asr.warm(engine, args)
        except SystemExit:
            raise
        except Exception as exc:
            log(f"server: warm failed for engine={engine}: {exc}")
            return {"ok": False, "engine": engine, "error": f"{type(exc).__name__}: {exc}"}
    return {"ok": True, "engine": engine}


# --------------------------------------------------------------------------- #
# HTML page (self-contained: inline CSS + JS, no external assets)             #
# --------------------------------------------------------------------------- #
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>vtt lab</title>
<style>
  :root { color-scheme: dark light; }
  * { box-sizing: border-box; }
  body { font: 15px/1.5 system-ui, sans-serif; margin: 0;
         background: #14161a; color: #e6e8eb; }
  .wrap { max-width: 880px; margin: 0 auto; padding: 24px 18px 60px; }
  h1 { font-size: 20px; margin: 0 0 4px; }
  .sub { color: #9aa3ad; font-size: 13px; margin: 0 0 18px; }
  .card { background: #1c1f25; border: 1px solid #2a2e36; border-radius: 10px;
          padding: 16px; margin-bottom: 16px; }
  label { display: block; font-size: 13px; color: #b6bdc6; margin: 0 0 4px; }
  input[type=text], select { width: 100%; padding: 9px 10px; font-size: 14px;
          background: #0f1115; color: #e6e8eb; border: 1px solid #2a2e36;
          border-radius: 7px; }
  .row { display: flex; gap: 12px; flex-wrap: wrap; align-items: end; }
  .row > div { flex: 1 1 160px; }
  .checks { display: flex; gap: 18px; flex-wrap: wrap; margin: 12px 0 4px; }
  .checks label { display: flex; align-items: center; gap: 6px; margin: 0;
          color: #d6dae0; font-size: 14px; cursor: pointer; }
  button { margin-top: 14px; padding: 10px 18px; font-size: 15px; font-weight: 600;
          background: #3b82f6; color: #fff; border: 0; border-radius: 8px; cursor: pointer; }
  button:disabled { opacity: .55; cursor: default; }
  .pill { display: inline-block; font-size: 12px; padding: 2px 8px; border-radius: 99px;
          border: 1px solid #2a2e36; }
  .ok { color: #34d399; border-color: #1f6f53; }
  .off { color: #f59e0b; border-color: #7a5512; }
  .err { color: #f87171; }
  .meta { color: #9aa3ad; font-size: 13px; margin: 0 0 10px; }
  pre { white-space: pre-wrap; word-wrap: break-word; background: #0f1115;
        border: 1px solid #2a2e36; border-radius: 8px; padding: 12px;
        max-height: 460px; overflow: auto; font-size: 13px; }
  h2 { font-size: 15px; margin: 18px 0 6px; }
  .hidden { display: none; }
  a { color: #7dd3fc; }
</style>
</head>
<body>
<div class="wrap">
  <h1>vtt lab</h1>
  <p class="sub">Paste a video URL -> transcript. Summaries use the lab LLM only
     (<span id="labstate" class="pill off">checking…</span>).</p>

  <div class="card">
    <label for="url">Video URL</label>
    <input id="url" type="text" placeholder="https://www.youtube.com/watch?v=…"
           autocomplete="off" autofocus>
    <div class="row" style="margin-top:12px">
      <div>
        <label for="engine">Engine</label>
        <select id="engine">
          <option value="parakeet" selected>parakeet</option>
          <option value="nemotron">nemotron</option>
        </select>
      </div>
    </div>
    <div class="checks">
      <label><input id="captions_first" type="checkbox"> captions-first</label>
    </div>
    <button id="go">Transcribe</button>
  </div>

  <div id="status" class="card hidden"></div>

  <div id="result" class="card hidden">
    <p id="rmeta" class="meta"></p>
    <div id="summarybox" class="hidden">
      <h2>Summary</h2>
      <pre id="summary"></pre>
    </div>
    <h2>Transcript</h2>
    <pre id="transcript"></pre>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);

async function refreshHealth() {
  try {
    const r = await fetch('/health');
    const j = await r.json();
    const el = $('labstate');
    if (j.lab_llm) { el.textContent = 'lab LLM: ' + j.lab_llm; el.className = 'pill ok'; }
    else { el.textContent = 'lab LLM down — summaries skipped'; el.className = 'pill off'; }
  } catch (e) {
    $('labstate').textContent = 'health check failed';
    $('labstate').className = 'pill err';
  }
}

// Server and exception text is DATA: it goes into a text node, never into innerHTML.
function showError(st, text) {
  const span = document.createElement('span');
  span.className = 'err';
  span.textContent = text;
  st.replaceChildren(span);
}

async function transcribe() {
  const url = $('url').value.trim();
  if (!url) { $('url').focus(); return; }
  const body = {
    url,
    engine: $('engine').value,
    captions_first: $('captions_first').checked,
  };
  $('go').disabled = true;
  $('result').classList.add('hidden');
  const st = $('status');
  st.classList.remove('hidden');
  st.textContent = 'working… transcription can take a while (model load + decode).';

  try {
    const r = await fetch('/transcribe', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const j = await r.json();
    if (!j.ok) {
      showError(st, 'Error: ' + (j.error || 'unknown'));
      return;
    }
    st.classList.add('hidden');
    const meta = j.meta || {};
    const bits = [];
    if (meta.title) bits.push(meta.title);
    if (meta.platform) bits.push(meta.platform);
    if (meta.language) bits.push('lang ' + meta.language);
    bits.push(j.skipped ? 'already transcribed (cached)' : 'fresh run');
    bits.push('folder: ' + j.folder);
    $('rmeta').textContent = bits.join('  •  ');
    if (j.summary) {
      $('summary').textContent = j.summary;
      $('summarybox').classList.remove('hidden');
    } else {
      $('summarybox').classList.add('hidden');
    }
    $('transcript').textContent = j.transcript || '(no transcript text)';
    $('result').classList.remove('hidden');
  } catch (e) {
    showError(st, 'Request failed: ' + e);
  } finally {
    $('go').disabled = false;
  }
}

$('go').addEventListener('click', transcribe);
$('url').addEventListener('keydown', (e) => { if (e.key === 'Enter') transcribe(); });
refreshHealth();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "vtt-lab/1.0"

    # ----- security headers on EVERY response (audit 2026-11-14, item 7) -----
    # They are added in end_headers(), not only in _send(): the stdlib's own error pages
    # (send_error — an unsupported method such as OPTIONS or HEAD -> 501, a bad request line ->
    # 400, too many header lines -> 431) never pass through _send(), and OPTIONS / used to answer
    # the stdlib text/html 501 page with none of them (audit rework 2026-11-15). Anything that
    # does not set its own CSP — every answer but the page — gets the inert _DATA_CSP. (A request
    # line the stdlib cannot read a version from is answered HTTP/0.9-style, a bare body with no
    # status line or headers at all; no browser sends one, or accepts that answer on this port.)
    def send_response_only(self, code, message=None) -> None:
        self._header_names = set()
        self._status_code = code
        super().send_response_only(code, message)

    def send_header(self, keyword, value) -> None:
        if not hasattr(self, "_header_names"):
            self._header_names = set()
        self._header_names.add(keyword.lower())
        super().send_header(keyword, value)

    def end_headers(self) -> None:
        if getattr(self, "_status_code", 200) >= 200:      # never on a 100 Continue
            sent = getattr(self, "_header_names", set())
            for name, value in _COMMON_HEADERS:
                if name.lower() not in sent:
                    self.send_header(name, value)
            if "content-security-policy" not in sent:
                self.send_header("Content-Security-Policy", _DATA_CSP)
        super().end_headers()

    # ----- helpers -----
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if ctype.startswith("text/html"):          # our own page; end_headers() adds the rest
            self.send_header("Content-Security-Policy", _PAGE_CSP)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"),
                   "application/json; charset=utf-8")

    def log_message(self, fmt, *args) -> None:    # route access logs through our logger
        log("server: " + (fmt % args))

    def _refused(self) -> bool:
        """Apply the loopback guard; answer 403 and return True when the request is refused."""
        reason = request_refusal(self.command, self.headers, self.server.server_address[1])
        if reason is None:
            return False
        log(f"server: request guard refused {self.command} {self.path}: {reason}")
        self._json({"ok": False, "error": f"refused: {reason}"}, code=403)
        return True

    # ----- routes -----
    def do_GET(self) -> None:
        if self._refused():
            return
        path = self.path.split("?", 1)[0]
        if path == "/health":
            llm = _lab_llm()
            self._json({"ok": True,
                        "lab_llm": llm[1] if llm else None,
                        "lab_base": LAB_LLM_BASE})
        elif path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        else:
            self._json({"ok": False, "error": "not found"}, code=404)

    def do_POST(self) -> None:
        if self._refused():
            return
        path = self.path.split("?", 1)[0]
        if path not in ("/transcribe", "/warm"):
            self._json({"ok": False, "error": "not found"}, code=404)
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._json({"ok": False, "error": "Content-Type must be application/json"}, code=415)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            req = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(req, dict):
                raise ValueError("body must be a JSON object")
        except Exception as exc:
            self._json({"ok": False, "error": f"bad JSON body: {exc}"})
            return
        # _transcribe / _warm are fully fail-soft; neither raises. _transcribe
        # names honest statuses (400/503) via the internal http_status key.
        out = _warm(req) if path == "/warm" else _transcribe(req)
        self._json(out, code=out.pop("http_status", 200))


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Lab HTTP server for the vtt transcription pipeline "
                    "(localhost-only; summaries target the lab LLM only).")
    ap.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("VTT_PORT", "8177")),
                    help="bind port (default: 8177 V2 / $VTT_PORT)")
    ap.add_argument("--lab-url", default=None,
                    help="override the lab LLM /v1 base "
                         "(default: $VTT_LAB_LLM_URL or http://127.0.0.1:8090/v1)")
    args = ap.parse_args()

    if args.lab_url:
        global LAB_LLM_BASE
        LAB_LLM_BASE = args.lab_url

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    host = args.host if args.host not in ("0.0.0.0", "::") else "127.0.0.1"
    log(f"vtt lab server on http://{host}:{args.port}  (lab LLM: {LAB_LLM_BASE})")
    log("paste a video URL in the browser; summaries skipped if the lab is down. "
        "The cook's :8080 is never used.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log("shutting down")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
