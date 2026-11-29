"""
ptyd — the session daemon. A long-lived process, SEPARATE from the web server,
that OWNS the PTYs. This is the part that earns its keep: agents keep running when
the web app restarts or the browser disconnects (PLAN.md "the part that earns its
keep = persistence").

Exposes a small loopback HTTP/WS API on 127.0.0.1:8022 (internal; the public web
app on 8021 proxies to it):

  GET    /health
  GET    /sessions                 -> list {sessions, closed_on_request}
  POST   /sessions                 -> spawn {argv, cwd, env, cols, rows, label}
  DELETE /sessions/{id}            -> kill (SIGTERM)
  DELETE /sessions/{id}?force=1    -> remove (SIGKILL + drop)
  POST   /sessions/{id}/resize     -> {cols, rows}
  POST   /sessions/{id}/input      -> {data} (raw text; convenience for tests)
  POST   /sessions/{id}/gc_subscribers -> drop orphaned subscriber queues (relief lever)
  WS     /attach/{id}              -> replays ring, then streams output; recv input/resize frames

Bind 127.0.0.1 ONLY. The WS lets a client run commands — fine locally, an RCE
surface if ever exposed. See PLAN.md "Security". Binding loopback does not stop a web
page from reaching it through the browser, so every request also passes the Host +
Origin guard in ptyd/request_guard.py (audit 2026-11-14).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import signal
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from .input_ledger import DIRECT, is_human
from .manager import SessionManager, SessionLimitError
from .session import LINE_GUARDS
from .request_guard import LoopbackGuard, ResponseHeaders, wrap_outermost

log = logging.getLogger("ptyd.daemon")

# --- snapshot rendering ------------------------------------------------------
# The ring is the RAW PTY byte stream (full of cursor moves / colour escapes). A
# text mirror that prints it verbatim shows garbage, so we offer rendered modes:
#   render=screen : run the bytes through a pyte terminal emulator -> the current
#                   visible screen as clean text.
#   render=strip  : just strip ANSI/control sequences (keeps full history, no grid).
#   render=raw    : the raw bytes (default; what xterm.js wants).
_ANSI_RE = re.compile(
    rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"          # OSC ... BEL/ST
    rb"|\x1b[P^_].*?\x1b\\"                          # DCS/PM/APC ... ST
    # CSI, with the FULL ECMA-48 parameter-byte range 0x30-0x3F. The previous class was
    # `[0-9;?]`, which omits `:`, `<`, `=` and `>` — so a private-parameter sequence like
    # ESC[>0q or ESC[>4;1m did not match here, the lone ESC was eaten by the control-char
    # alternative below, and the BODY was left in the "clean" text. An audit found `[>0q[>4;1m`
    # opening a captured ring; five of seven CLIs emit these at boot (terminal-identity and
    # modifyOtherKeys queries), 6-24 orphans per capture.
    rb"|\x1b\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"    # CSI
    rb"|\x1b[@-Z\\-_]"                               # 2-char escapes
    rb"|[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",          # other control chars (keep \t,\n,\r)
    re.DOTALL,
)

# only render at most the last N bytes (a full screen repaint is well within this;
# bounds CPU so the 10s poller can't be stalled by a multi-MB ring).
_RENDER_TAIL_BYTES = 256 * 1024


def _strip_ansi(raw: bytes) -> str:
    return _ANSI_RE.sub(b"", raw).decode("utf-8", "replace")


# pyte's Screen.display does `wcwidth(char[0])` on every cell (screens.py:241) and
# blows up with `IndexError: string index out of range` when a cell's data is the
# EMPTY string. Such cells are pyte's own doing: drawing a wide char (CJK, an emoji
# in a spinner) writes the char at x and a stub cell with data="" at x+1; overwrite
# the LEAD cell with a narrow one — routine for any repainting TUI — and the orphaned
# stub is rendered directly, with nothing at char[0].
#
# 2026-07-12 (run ..._0005): one pane hit this and EVERY render=screen snapshot 500'd
# for ~15 min — 6,984 tracebacks in ptyd_suite.log. The conveyor engine reads pane
# tails to see liveness, saw nothing, timed out the turn, and the run blocked.
# A snapshot must NEVER 500 on a renderable pane: fall back to a per-line render that
# treats an empty cell as a space, and warn ONCE (per process) instead of per request.
_render_warned = False


def _warn_empty_cell_once(exc: Exception) -> None:
    global _render_warned
    if not _render_warned:
        _render_warned = True
        log.warning(
            "pyte screen.display raised %r (empty char cell — orphaned wide-char stub); "
            "rendering those cells as spaces. Further occurrences are not logged.", exc,
        )


def _display_lines(screen) -> list[str]:
    """screen.display, but tolerant of the empty-cell IndexError."""
    try:
        return list(screen.display)
    except IndexError as e:
        _warn_empty_cell_once(e)
    return [_render_line(screen, y) for y in range(screen.lines)]


def _render_line(screen, y: int) -> str:
    """pyte's own render for one line, with the empty cell treated as a space."""
    line = screen.buffer[y]
    out: list[str] = []
    is_wide = False
    for x in range(screen.columns):
        if is_wide:      # skip the stub that follows a wide char
            is_wide = False
            continue
        try:
            char = line[x].data
        except Exception:
            char = " "
        if not char:     # the orphaned stub itself — hold the column, don't crash
            out.append(" ")
            continue
        try:
            is_wide = _wcwidth(char[0]) == 2
        except Exception:
            is_wide = False
        out.append(char)
    return "".join(out)


try:                                     # pyte's own width function (a pyte dependency)
    from wcwidth import wcwidth as _wcwidth
except Exception:                        # pragma: no cover - keeps the fallback renderable
    def _wcwidth(_c: str) -> int:
        return 1


def _render_screen(raw: bytes, cols: int, rows: int) -> str:
    """Render the raw PTY stream into the current visible screen via pyte."""
    try:
        import pyte
    except Exception:
        return _strip_ansi(raw)
    cols = max(1, min(int(cols or 80), 1000))
    rows = max(1, min(int(rows or 24), 400))
    if len(raw) > _RENDER_TAIL_BYTES:
        raw = raw[-_RENDER_TAIL_BYTES:]
    screen = pyte.Screen(cols, rows)
    stream = pyte.ByteStream(screen)
    try:
        stream.feed(raw)
    except Exception:
        return _strip_ansi(raw)
    try:
        lines = _display_lines(screen)
    except Exception:      # last resort: a snapshot NEVER fails on a live pane
        return _strip_ansi(raw)
    return "\n".join(line.rstrip() for line in lines).rstrip("\n")

# Whether ptyd kills its children when it shuts down. Default: yes (clean box).
# Set PTYD_DETACH=1 to leave children running (true daemon persistence).
KILL_CHILDREN_ON_EXIT = os.environ.get("PTYD_DETACH", "0") != "1"

# A controlled base environment for spawned children (don't leak the daemon's
# full env blindly; pass a minimal, predictable set + caller overrides).
_BASE_ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "SHELL")


# --- pane env hygiene: a pane is a WORKSPACE, not a suite service ------------
# The suite's launcher exports the LIVE service ports into every process it starts
# (start_suite.sh -> PTYD_PORT=8032 / PTYD_BASE / OBSERVATORY_PORT=8031 / VTT_PORT /
# STT_PORT -> ptyd -> the observatory). Those callers then hand us an env dict — the
# observatory's is its whole os.environ — so every pane was BORN holding production's
# ports as its defaults. Live consequence (2026-07-13, run 0014): a crew agent started
# a "throwaway" ptyd inside its pane; that daemon read the inherited PTYD_PORT=8032,
# tried to bind PRODUCTION's port, and its teardown then killed the production daemon.
# (Same class as the CLAUDE_CODE_SESSION_ID inherited-env leak, 2026-06-12.)
#
# So the service vars are dropped HERE — at the one place every pane is born, after the
# caller's env is merged in, so NO caller can plant them (defence the callers can't skip).
# Nothing legitimately needs them: the tools that talk to the suite from inside a pane
# (crewctl, train_cli/bin/<role>, the observatory's ptyd_client) each resolve an explicit
# 127.0.0.1:8031/:8032 default when the var is absent, so they still reach the suite —
# while a daemon STARTED in a pane now falls back to its own project's port instead of
# production's.
#
# The scrubbed set is EVERYTHING the launcher exports into the suite's own processes —
# start_suite.sh + restart_ptyd.sh + the .suite.local.env they source. That is the whole
# PTYD_*, OBSERVATORY_*, VTT_*, STT_* family, so it covers the service's DATA stores
# (OBSERVATORY_AUDIT_ROOT / SESSIONS_DIR / CREW_BRIEFINGS_DIR) as well as its ports: those
# name the LIVE audit + briefing stores, and a throwaway tool run in a worktree pane must
# not silently read — or write — production's data any more than it may bind production's
# port. Same rule, same reason. `restart_observatory.sh` used to lean on inheriting them;
# it now sources .suite.local.env itself, so nothing needs the leak.
#
# Deliberately NOT scrubbed: the agent CLIs' own vars (ANTHROPIC_*, OPENAI_*, …) and
# PATH/HOME/TERM/LANG — a pane must stay a usable shell (the nvm PATH bootstrap that the
# codex/opencode spawns depend on lives in PATH).
_SERVICE_ENV_PREFIXES = (
    "PTYD_",            # PORT/BASE/HOST/WS_BASE/MAX_SESSIONS/RING_BYTES/DETACH/…
    "OBSERVATORY_",     # PORT/HOST + AUDIT_ROOT/SESSIONS_DIR/CREW_BRIEFINGS_DIR/TRAIN_DIR
    "VTT_",             # voice-in transcription service (:8077)
    "STT_",             # browser-facing voice sidecar (:8078)
    "CHATTERBOX_",      # Chatterbox TTS server endpoint (:8095) — a pane-run suitectl
                        # bound/dialled production's port (2026-10-30 isolated install trial)
)
_SERVICE_ENV_KEYS = frozenset({
    "TTS_SIDECAR_URL",                       # voice-out endpoint (head_animator)
    "WEB_PORT", "WEB_HOST", "WEB_URL",       # standalone pty_terminal webapp (:8021)
})


def is_service_env_key(key: str) -> bool:
    """True if `key` names one of the SUITE's own service endpoints (see above)."""
    return key in _SERVICE_ENV_KEYS or key.startswith(_SERVICE_ENV_PREFIXES)


def scrub_service_env(env: dict[str, str]) -> dict[str, str]:
    """Drop the suite's service env from a child's environment. Returns a NEW dict."""
    return {k: v for k, v in env.items() if not is_service_env_key(k)}


def _base_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _BASE_ENV_KEYS if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


manager = SessionManager(
    max_sessions=int(os.environ.get("PTYD_MAX_SESSIONS", "16")),
    ring_bytes=int(os.environ.get("PTYD_RING_BYTES", str(2 * 1024 * 1024))),
    idle_kill_seconds=(
        float(os.environ["PTYD_IDLE_KILL"])
        if os.environ.get("PTYD_IDLE_KILL")
        else None
    ),
)

app = FastAPI(title="ptyd", docs_url=None, redoc_url=None)
# Host + Origin guard on every http AND websocket request (DNS rebinding, cross-site POST and
# cross-site WebSocket) — see ptyd/request_guard.py. Origin-less callers (the observatory's
# httpx/websockets clients, the webapp relay, the CLIs, curl) are unaffected.
app.add_middleware(LoopbackGuard)
# nosniff / no-referrer / no framing / an inert CSP on every response but a 304, and ptyd sends
# no 304s (audit item 7, 304 rule 2026-11-22), wrapped
# around the WHOLE app: outside the guard (its refusals carry them) and outside Starlette's own
# ServerErrorMiddleware (its 500 for an unhandled exception skipped them under add_middleware).
wrap_outermost(app, ResponseHeaders)


@app.on_event("startup")
async def _startup() -> None:
    loop = asyncio.get_running_loop()
    manager.bind_loop(loop)
    manager.start_pruner()


@app.on_event("shutdown")
async def _shutdown() -> None:
    manager.shutdown(kill_children=KILL_CHILDREN_ON_EXIT)


@app.get("/health")
async def health() -> dict:
    return {
        "ok": True,
        "live": manager.live_count,
        "max": manager.max_sessions,
        "detach": not KILL_CHILDREN_ON_EXIT,
    }


@app.get("/sessions")
async def list_sessions() -> dict:
    # closed_on_request: the ids a client ended through DELETE, kept after their rows are gone,
    # so a poller can tell a requested close from a crash (Closed Sessions: closed vs CRASHED).
    return {"sessions": manager.list(), "closed_on_request": manager.closed_on_request()}


@app.post("/sessions")
async def spawn_session(body: dict) -> JSONResponse:
    argv = body.get("argv")
    if isinstance(argv, str):
        argv = ["/bin/bash", "-lc", argv]
    if not isinstance(argv, list) or not argv:
        return JSONResponse({"error": "argv (list) required"}, status_code=400)
    cwd = body.get("cwd") or os.getcwd()
    cols = int(body.get("cols", 80))
    rows = int(body.get("rows", 24))
    label = body.get("label")
    transcript_path = body.get("transcript_path")
    env = _base_env()
    if isinstance(body.get("env"), dict):
        env.update({str(k): str(v) for k, v in body["env"].items()})
    # AFTER the merge: the caller's env cannot reintroduce the suite's own service
    # ports (see scrub_service_env). Every pane is born through this one endpoint.
    env = scrub_service_env(env)
    try:
        sess = manager.spawn(argv, cwd, env=env, cols=cols, rows=rows, label=label,
                             transcript_path=transcript_path)
    except SessionLimitError as e:
        return JSONResponse({"error": str(e)}, status_code=429)
    except (ValueError, FileNotFoundError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(sess.info(), status_code=201)


@app.delete("/sessions/{sid}")
async def kill_session(sid: str, force: int = 0) -> JSONResponse:
    if force:
        # remove() does a brief reap; run it off the event loop so a slow reap
        # can't stall the daemon for other requests.
        ok = await asyncio.to_thread(manager.remove, sid, close_request=True)
    else:
        ok = manager.kill(sid, signal.SIGTERM, close_request=True)
    if not ok:
        return JSONResponse({"error": "no such session"}, status_code=404)
    return JSONResponse({"ok": True})


@app.post("/sessions/{sid}/resize")
async def resize_session(sid: str, body: dict) -> JSONResponse:
    sess = manager.get(sid)
    if sess is None:
        return JSONResponse({"error": "no such session"}, status_code=404)
    sess.resize(int(body.get("cols", 80)), int(body.get("rows", 24)))
    return JSONResponse({"ok": True})


@app.post("/sessions/{sid}/input")
async def input_session(sid: str, body: dict) -> JSONResponse:
    """Write into the session's PTY. Accepts {data} (text) or {data_b64} (raw bytes).

    Answers HONESTLY: a PTY master's buffer is small and only drains as fast as the
    child reads, so a long message (a multi-KB briefing) can be partially placed.
    The session drains it (see PtySession.write_async), and we report what landed:
    {ok, written, dropped}. ok=false means the child did NOT get all of it — the
    caller must not treat a truncated prompt as sent. Additive shape: callers that
    only look at `ok` (and at the 200) behave exactly as before on the happy path.
    """
    sess = manager.get(sid)
    if sess is None:
        return JSONResponse({"error": "no such session"}, status_code=404)
    if "data_b64" in body:
        data = base64.b64decode(body["data_b64"])
    else:
        data = str(body.get("data", "")).encode()
    # HUMAN input is recorded here, at the one boundary where it is still exactly what was sent
    # (see input_ledger.py). Two things this must NOT do, both of which the first cut got wrong:
    #   * it must not label the route. This endpoint is also crew briefings, conveyor setup,
    #     /model, loop-engine commands and control keys — all one funnel in observatory.actions.
    #     Only a caller that DECLARES a human source produces an event; everything else records
    #     nothing at all.
    #   * it must not record before delivery. deliver_input writes first and assembles only the
    #     prefix the kernel accepted, so a refused send — never said to anybody — records nothing.
    source = str(body.get("source") or "")
    # `atomic` says WHAT these bytes are, and only the caller knows. A composer MESSAGE is one
    # thing a person sent — embedded newlines are its text, and it ends at the trailing submit.
    # A KEYSTROKE write (the Enter that submits it 0.15 s later, a control key, a menu answer)
    # obeys line-editor semantics instead: Enter submits what is pending, Ctrl-C abandons it,
    # backspace edits it. Assuming `atomic` for everything made the Enter its own empty message
    # and swallowed the line it was submitting — the real composer path (two calls: text, then
    # Enter) then recorded NOTHING, while every unit test used the one-call form and passed.
    guard = str(body.get("line_guard") or "")
    expect = body.get("expect") if isinstance(body.get("expect"), dict) else None
    res = await sess.deliver_input(data, source if is_human(source) else None,
                                   atomic=bool(body.get("atomic", False)),
                                   line_guard=guard if guard in LINE_GUARDS else "",
                                   expect=expect)
    # The committed IDENTITY travels back to the caller. Without it the observatory has to
    # reconnect its own history record to this write by text or ordinal — the guessing this whole
    # design exists to remove. `session_started_at` pins the session INSTANCE, so a recycled
    # pane id can never be mistaken for the same conversation.
    out = {
        "ok": res["complete"],
        "written": res["written"],
        "dropped": res["dropped"],
        "input_seq": res.get("input_seq", 0),
        "input_events": res.get("input_events", []),
        "session_started_at": sess.created_at,
    }
    # line_guard is echoed so a caller can tell a guard-aware ptyd from an older one
    # `why`: ptyd's own short reason for an exact-guard refusal (a row NUMBER, never screen text)
    for key in ("line_guard", "refused", "why", "pending_chars", "pending_sources"):
        if key in res:
            out[key] = res[key]
    if res.get("refused"):
        out["pending_digest"] = sess.pending_digest()
    return JSONResponse(out)


@app.get("/sessions/{sid}/input_log")
async def input_log(sid: str, after: int = 0):
    """READ-ONLY: the submitted-line events for a session after `after` (see input_ledger.py).

    The output ring answers "what did this pane show"; this answers "what did somebody type",
    which no rendering can be trusted to say — codex never paints the submitted prompt at all,
    claude tears it mid-repaint, grok and antigravity cannot express the same message twice.

    The reader keeps the last seq it consumed, so a slow poll or an observatory restart re-reads
    exactly what it missed and nothing it already holds: exactly-once with no content comparison
    anywhere. Returns ``{ok, seq, first_seq, gap, events:[{seq, source, at, text, mixed?}]}``.

    ``gap`` is how many messages after ``after`` retention discarded before this reader arrived.
    It is reported rather than left implicit because a short answer and a complete one look
    identical: a reader that cannot tell them apart silently drops turns the operator really sent.
    """
    sess = manager.get(sid)
    if sess is None:
        return JSONResponse({"error": "no such session"}, status_code=404)
    # `line` / `machine`: EVERY submitted line is numbered in the order the child received it,
    # and human events carry their `line`; machine-only lines come as `{line, at, digest, chars}`
    # (never text). Together they are the pane's whole input stream — what a reader needs to tell
    # a person's line from a machine's identical one. Additive: older readers ignore both.
    after_line = 0
    if after:
        held = sess.input_since(0)
        after_line = next((e["line"] for e in reversed(held) if e["seq"] <= after), 0)
    return JSONResponse({"ok": True, "seq": sess.input_seq(),
                         "first_seq": sess.input_first_seq(),
                         "gap": sess.input_gap_after(after),
                         "session_started_at": sess.created_at,
                         "line": sess.input_line(),
                         "machine": sess.input_machine_since(after_line),
                         **sess.input_pending(),
                         "events": sess.input_since(after)})


# The render cache below keeps an IDLE pane's poll free, but a pane that is always printing
# (claude's status spinner bumps the ring seq every tick) misses it on every poll, and a pyte
# parse of its 256 KB tail costs 0.3-0.7 s. Run inline, that parse froze the ONE event loop
# every other request shares: /sessions, get_session, raw attach snapshots all queued behind
# it, p90 /sessions went 1 ms -> 333 ms (2026-10-24) and the observatory's Crew/Terminal pages
# lagged by seconds. So the parse runs on a small worker pool (the loop keeps serving between
# GIL slices), and concurrent polls of the same (session, mode, seq, geometry) share ONE parse
# instead of each paying for it. Output is byte-identical to the inline render — no staleness,
# which the send-and-verify callers depend on.
_RENDER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ptyd-render")
_render_inflight: dict[tuple, asyncio.Future] = {}


def _render_text(raw: bytes, render: str, cols: int, rows: int) -> str:
    return _render_screen(raw, cols, rows) if render == "screen" else _strip_ansi(raw)


async def _rendered(sess, render: str) -> str:
    """The `render` ('screen' | 'strip') text of `sess`, cached by output seq + geometry."""
    cols, rows, seq = sess.cols, sess.rows, sess.ring_seq()
    text = sess.render_cache_get(render, cols, rows, seq)
    if text is not None:
        return text
    key = (sess.id, render, cols, rows, seq)
    fut = _render_inflight.get(key)
    if fut is None:
        raw = sess.snapshot()      # copied on the loop thread — the ring is never touched off it
        fut = asyncio.get_running_loop().run_in_executor(
            _RENDER_POOL, _render_text, raw, render, cols, rows)
        _render_inflight[key] = fut

        def _done(f: asyncio.Future) -> None:
            _render_inflight.pop(key, None)
            if not f.cancelled() and f.exception() is None:
                sess.render_cache_put(render, cols, rows, seq, f.result())
        fut.add_done_callback(_done)
    # shield: one poller hanging up must not cancel the parse the others are waiting on
    return await asyncio.shield(fut)


def _render_guard(raw: bytes, cols: int, rows: int):
    """``(text, screen, stream)``: the screen like :func:`_render_screen`, KEEPING the pyte screen
    and stream it was rendered with (the session's GUARD SCREEN — an ``exact`` commit brings it up
    to date with only the output since). ``screen`` is ``None`` when pyte cannot render it."""
    try:
        import pyte
    except Exception:
        return _render_screen(raw, cols, rows), None, None
    c = max(1, min(int(cols or 80), 1000))
    r = max(1, min(int(rows or 24), 400))
    if len(raw) > _RENDER_TAIL_BYTES:
        raw = raw[-_RENDER_TAIL_BYTES:]
    screen = pyte.Screen(c, r)
    stream = pyte.ByteStream(screen)
    try:
        stream.feed(raw)
        text = "\n".join(line.rstrip() for line in _display_lines(screen)).rstrip("\n")
    except Exception:
        return _render_screen(raw, cols, rows), None, None
    return text, screen, stream


def _text_tail(text: str, rows: int) -> str:
    """``text`` from the row holding its ``rows``-th last NON-BLANK line down to the end (all of
    it when it holds fewer). Blank rows inside the tail are kept."""
    lines = text.split("\n")
    seen = 0
    for k in range(len(lines) - 1, -1, -1):
        if lines[k].strip():
            seen += 1
            if seen == rows:
                return "\n".join(lines[k:])
    return text


@app.get("/sessions/{sid}/snapshot")
async def snapshot_session(sid: str, encoding: str = "utf8",
                           render: str = "raw", tail_rows: int = 0,
                           guard: int = 0) -> JSONResponse:
    """B1: HTTP read of the ring buffer (the 10s poller uses this instead of a
    short-lived WS per session). encoding=utf8 (default, errors=replace) | b64.
    render=raw (default, for xterm.js) | screen (pyte-rendered visible screen, for
    the text mirror) | strip (ANSI stripped, keeps history).

    ``tail_rows`` (render=screen only, > 0): answer only the screen's last ``tail_rows`` rows that
    hold text, down to its end — the observatory's send gate reads no more than it checks (card
    send-gate-finish-the-train-s-own-send). The screen is still rendered whole (one cached render);
    the answer says ``tail_rows`` when it applied the cut. An older client never sends it.

    ``guard`` (render=screen only): render FRESH and keep the pyte screen as the session's GUARD
    SCREEN; the answer's ``guard`` (``{total, cols, rows}``) names it — the ``exact`` line guard's
    ``expect.screen`` checks the rows the caller decided on against it, brought up to date at the
    commit with only the output since (card send-gate-finish-the-train-s-own-send)."""
    sess = manager.get(sid)
    if sess is None:
        return JSONResponse({"error": "no such session"}, status_code=404)
    cut = 0
    # the OUTPUT REVISION this answer shows (the ring's seq, read with no await before the render
    # that uses the same seq) — an engine finishing its own send commits its Enter only while the
    # pane has printed nothing since (the ``exact`` line guard's ``output_seq``)
    out_seq = sess.ring_seq()
    guarded = None
    if render == "screen" and guard:
        raw, total, cols, rows = sess.snapshot(), sess.ring_total(), sess.cols, sess.rows
        text, scr, stream = await asyncio.get_running_loop().run_in_executor(
            _RENDER_POOL, _render_guard, raw, cols, rows)
        if scr is not None:
            sess.set_guard_screen(scr, stream, total, cols, rows, _display_lines, look=text)
            guarded = {"total": total, "cols": cols, "rows": rows}
        if tail_rows and tail_rows > 0:
            text = _text_tail(text, int(tail_rows))
        out = text.encode("utf-8")
    elif render in ("screen", "strip"):
        text = await _rendered(sess, render)
        if render == "screen" and tail_rows and tail_rows > 0:
            text, cut = _text_tail(text, int(tail_rows)), int(tail_rows)
        out = text.encode("utf-8")
    else:
        out = sess.snapshot()
    body = (
        base64.b64encode(out).decode("ascii") if encoding == "b64"
        else out.decode("utf-8", errors="replace")
    )
    reply = {
        "id": sess.id, "alive": sess.alive, "exit_code": sess.exit_code,
        "cols": sess.cols, "rows": sess.rows, "encoding": encoding,
        "render": render, "bytes": body, "output_seq": out_seq,
    }
    if guarded is not None:
        reply["guard"] = guarded
    if cut:
        reply["tail_rows"] = cut
    return JSONResponse(reply)


@app.post("/sessions/{sid}/gc_subscribers")
async def gc_subscribers(sid: str):
    """Operator relief lever: drop orphaned subscriber queues (dead consumers)
    that _broadcast keeps fanning output into and pegging the loop. Zero-downtime
    — does NOT touch the PTY/child, so the agent keeps running. See
    PtySession.reap_stale_subscribers for the (operator-triggered only) heuristic.
    """
    sess = manager.get(sid)
    if sess is None:
        return JSONResponse({"error": "no such session"}, status_code=404)
    before = sess.info()["subscribers"]
    dropped = sess.reap_stale_subscribers()
    return {"id": sid, "before": before, "dropped": dropped, "after": before - dropped}


@app.websocket("/attach/{sid}")
async def attach(ws: WebSocket, sid: str) -> None:
    await ws.accept()
    sess = manager.get(sid)
    if sess is None:
        await ws.send_json({"type": "error", "error": "no such session"})
        await ws.close()
        return

    queue = sess.subscribe()
    out_task = in_task = None
    try:
        # Replay the ring so the client redraws current state instantly. Bounded:
        # a half-open peer must not wedge us on the up-to-2MB replay send (OS TCP
        # timeout is minutes) — that would leak this subscriber before the pump
        # tasks even exist.
        #
        # Optional ?replay=<bytes> caps the replay to the TAIL of the ring. Default is
        # the full ring (unchanged for the base pty_terminal renderer). The observatory
        # grid attaches up to a dozen panes at once on every page swap; a full 2MB-per-pane
        # replay = ~24MB of ANSI parsed+rendered in one burst = the swap-lag. Alt-screen
        # TUIs (claude/codex) repaint their whole screen on the next frame anyway, so the
        # tail is enough to redraw current state — the deep history is wasted on them.
        backlog = sess.snapshot()
        if backlog:
            try:
                cap = int(ws.query_params.get("replay", "0"))
            except (TypeError, ValueError):
                cap = 0
            if cap > 0 and len(backlog) > cap:
                backlog = backlog[-cap:]   # tail slice; a torn leading escape is overwritten on repaint
            await asyncio.wait_for(ws.send_bytes(backlog), timeout=15)

        async def pump_output() -> None:
            while True:
                chunk = await queue.get()
                if chunk is None:  # EOF sentinel
                    with contextlib.suppress(Exception):
                        await ws.send_json(
                            {"type": "exit", "exit_code": sess.exit_code}
                        )
                    return
                # Bounded send: a half-open peer can't strand this task forever.
                await asyncio.wait_for(ws.send_bytes(chunk), timeout=15)

        async def pump_input() -> None:
            try:
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    if msg.get("bytes") is not None:
                        # The Terminal page's door: a human at a keyboard, so the source is known
                        # from the socket itself. Staged/committed on delivery like the HTTP door.
                        await sess.deliver_input(msg["bytes"], DIRECT)
                    elif msg.get("text") is not None:
                        # Text frames are JSON control: {t:'i',d}|{t:'r',cols,rows}
                        await _handle_control(sess, msg["text"])
            except WebSocketDisconnect:
                return

        out_task = asyncio.ensure_future(pump_output())
        in_task = asyncio.ensure_future(pump_input())
        # Either leg ending (browser disconnect, send-timeout on a dead peer, or
        # error) tears the pair down.
        await asyncio.wait({out_task, in_task}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # unsubscribe FIRST and synchronously — no await precedes it, so it runs
        # unconditionally even if this coroutine is itself being cancelled. The
        # old code did `with suppress(Exception): await out_task` BEFORE
        # unsubscribe; cancelling pump_output (parked on queue.get) made that
        # await re-raise CancelledError — a BaseException that suppress(Exception)
        # does NOT catch — so unsubscribe was skipped, leaking one dead queue per
        # disconnect. _broadcast then fanned every frame into those dead queues,
        # pegging the event loop at 100% CPU.
        sess.unsubscribe(queue)
        for t in (out_task, in_task):
            if t is not None and not t.done():
                t.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(
                *(t for t in (out_task, in_task) if t is not None),
                return_exceptions=True,
            )


async def _handle_control(sess, text: str) -> None:
    try:
        m = json.loads(text)
    except Exception:
        # raw text fallback — through the ledger like every other write (no human source), so
        # a line it submits is numbered in the session's input stream instead of passing unseen
        await sess.deliver_input(text.encode(), None)
        return
    t = m.get("t")
    if t == "i":  # input
        payload = str(m.get("d", "")).encode()
        await sess.deliver_input(payload, DIRECT)   # {t:'i'} frames are a human typing too
    elif t == "r":  # resize
        sess.resize(int(m.get("cols", 80)), int(m.get("rows", 24)))


def main() -> None:
    import uvicorn

    host = os.environ.get("PTYD_HOST", "127.0.0.1")
    # Standalone/dev default is the V2 standalone namespace (8122). Suite launch always
    # sets PTYD_PORT explicitly (8132) via suitectl — never silently fall back to V1 8022/8032.
    port = int(os.environ.get("PTYD_PORT", "8122"))
    # Explicit WS keepalive (defense-in-depth): detect dead/half-open peers at the
    # protocol layer so ws.receive() surfaces a disconnect within ~40s and the
    # /attach finally runs. Independent of uvicorn version defaults.
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level="warning",
        ws_ping_interval=20,
        ws_ping_timeout=20,
    )


if __name__ == "__main__":
    main()
