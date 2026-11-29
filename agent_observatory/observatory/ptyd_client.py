"""
ptyd_client — the ONLY module that talks to the ptyd PTY daemon.

holo_terminal.py and actions.py are thin adapters over THIS client, which speaks ptyd's
loopback HTTP/WS API (config.PTYD_BASE, default http://127.0.0.1:8032):

    GET  /sessions                      -> list_sessions()  (+ .closed_on_request)
    GET  /sessions/{id}/snapshot        -> snapshot(id)        (ring text; the poll read)
    GET  /sessions/{id}/input_log       -> input_log(id)       (the committed input ledger)
    POST /sessions                      -> spawn(argv, cwd, env, label, transcript_path)
    POST /sessions/{id}/input {data_b64}-> input(id, bytes)    (the write path)
    POST /sessions/{id}/resize          -> resize(id, cols, rows)
    DELETE /sessions/{id}[?force=1]     -> kill(id, force)
    GET  /health                        -> health()

Design constraints (so the read-only AST self-check in app.py still PASSES):
  * httpx only (already in the venv) — NO subprocess, NO file writes.
  * No privileged write literals anywhere in this file — the AST self-check guards this.
Synchronous on purpose: the callers (the 10s poller via to_thread, and the request
handlers) are synchronous.
"""

from __future__ import annotations

import base64
import os
import threading
from typing import Optional

import httpx

from . import config

_DEFAULT_TIMEOUT = 5.0
#: POST /input is the ONE call that legitimately takes its time: ptyd drains the write into
#: the PTY, waiting on a child that isn't reading, for up to PTYD_WRITE_DEADLINE (10s) before
#: it gives up and reports the drop. The client has to outlast that deadline — on the default
#: 5s the httpx read times out FIRST, so the caller never sees the honest {written, dropped}
#: verdict (it sees a transport error and has to guess) while ptyd goes on placing bytes in
#: the pane, so a retry would type the message twice. Wait for the verdict + a round-trip margin.
_INPUT_TIMEOUT = float(os.environ.get("PTYD_WRITE_DEADLINE", "10")) + 5.0
_client: Optional[httpx.Client] = None


class PtydUnavailable(RuntimeError):
    """ptyd is not reachable — surfaced loudly rather than silently faked."""


def _c() -> httpx.Client:
    global _client
    if _client is None:
        # ptyd is always a loopback service.  Inherited HTTP(S)_PROXY settings are
        # for optional external integrations and must never turn an unavailable
        # local daemon into a multi-second proxy timeout on the health endpoint.
        _client = httpx.Client(
            base_url=config.PTYD_BASE,
            # Keep an unavailable loopback daemon from blocking the observatory
            # health route.  Read/write calls that need longer budgets override
            # this at their individual request sites.
            timeout=httpx.Timeout(_DEFAULT_TIMEOUT, connect=0.5),
            trust_env=False,
        )
    return _client


def reset() -> None:
    """Drop the pooled client (tests / after a config change)."""
    global _client
    if _client is not None:
        try:
            _client.close()
        except Exception:
            pass
    _client = None


# ---- reads -----------------------------------------------------------------

def health() -> dict:
    try:
        r = _c().get("/health")
        return r.json() if r.status_code == 200 else {"ok": False}
    except httpx.HTTPError:
        return {"ok": False}


class _SessionRows(list):
    """List-compatible rows carrying whether the daemon positively supplied the envelope.

    ``closed_on_request`` is ``{session_id: requested_at}`` for the sessions a client ended
    through ``DELETE /sessions/{id}`` — kept by ptyd after their rows are gone, so a vanished
    pane can be told apart from a crashed one. Empty from an older ptyd that does not send it.
    """

    def __init__(self, rows=(), *, trusted: bool = True,
                 closed_on_request: Optional[dict] = None):
        super().__init__(rows)
        self.trusted = bool(trusted)
        self.closed_on_request = dict(closed_on_request or {})


def _closed_on_request(body: dict) -> dict:
    """``{id: requested_at}`` from ptyd's ``closed_on_request`` list; malformed entries skipped.

    Never affects ``trusted``: the list only ever turns a would-be CRASHED seal into CLOSED,
    so a bad entry is dropped rather than allowed to taint the sessions enumeration."""
    out: dict = {}
    rows = body.get("closed_on_request")
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("id") or "").strip()
        at = row.get("requested_at")
        if sid and isinstance(at, (int, float)) and not isinstance(at, bool):
            out[sid] = float(at)
    return out


def list_sessions(*, timeout: float | None = None) -> list[dict]:
    """All ptyd sessions (each: id, label, argv, cwd, pid, alive, agent_kind, env, …).

    The result stays list-compatible for historical callers, but ``trusted`` is false unless the
    ENTIRE response can prove its rows' identities.  In particular, silently filtering one
    id-less row would let a lifecycle caller mistake a malformed 200 for proof that the missing
    session is dead.
    """
    try:
        request_kwargs = {} if timeout is None else {"timeout": timeout}
        r = _c().get("/sessions", **request_kwargs)
        if r.status_code != 200:
            return _SessionRows(trusted=False)
        body = r.json()
        if not isinstance(body, dict) or not isinstance(body.get("sessions"), list):
            return _SessionRows(trusted=False)
        rows = body["sessions"]
        if any(not isinstance(row, dict) or not str(row.get("id") or "").strip()
               for row in rows):
            return _SessionRows(trusted=False)
        return _SessionRows(rows, trusted=True, closed_on_request=_closed_on_request(body))
    except Exception:  # noqa: BLE001 — ordinary callers retain their historical [] fallback
        return _SessionRows(trusted=False)


def list_sessions_checked() -> Optional[list[dict]]:
    """Like :func:`list_sessions`, but distinguishes "no sessions" from "query failed".

    ``list_sessions`` folds both into ``[]`` (fine for its callers — they degrade to "no
    signal"), which makes it useless to a caller that must FAIL SAFE on an unreachable ptyd
    rather than read a failed query as "nothing here". Returns ``None`` iff the query itself
    failed OR the response cannot be trusted as POSITIVE PROOF of what's alive — unreachable,
    non-200, a body that isn't valid JSON, a body with no ``sessions`` key at all (``.get(...,
    [])`` used to default a MISSING key to "confirmed empty", which is not the same claim as a
    present-and-empty list — audit 2026-07-14_0014, auditor NEEDS_FIX #2), a ``sessions`` value
    that isn't a list, or ANY entry in it that isn't a dict with a non-empty ``id`` (one
    unusable entry means the schema can't be trusted, so nothing in the response can be read as
    proof of absence either — dropping just that one entry, as a lesser fix would, still lets an
    entry belonging to a live session silently vanish from the id set). A real empty daemon
    still returns ``[]`` for an explicit, well-formed, empty ``sessions`` list. Deliberately a
    broad catch (not just ``httpx.HTTPError``): a 200 with a malformed/undecodable body is
    EXACTLY the kind of failure a fail-safe caller must not read as "confirmed zero sessions"
    (auditor NEEDS_FIX #1 — a raised ``.json()`` used to escape this function uncaught and land
    the exception on the CALLER's fail-open boundary instead)."""
    try:
        r = _c().get("/sessions")
        if r.status_code != 200:
            return None
        body = r.json()
        if not isinstance(body, dict) or "sessions" not in body:
            return None                          # no explicit claim about sessions — not proof
        sessions = body["sessions"]
        if not isinstance(sessions, list):
            return None
        for s in sessions:
            if not isinstance(s, dict) or not str(s.get("id") or "").strip():
                return None                       # one unusable entry taints the whole answer
        return sessions
    except Exception:  # noqa: BLE001 — any failure here must degrade to None, never raise
        return None


def get_session(sid: str) -> Optional[dict]:
    for s in list_sessions():
        if s.get("id") == sid:
            return s
    return None


def snapshot(sid: str, timeout: float = _DEFAULT_TIMEOUT, render: str = "raw") -> str:
    """The session's recent output as text. render: raw (xterm bytes) | screen
    (pyte-rendered visible screen, for the text mirror) | strip (ANSI stripped,
    keeps history). '' if gone/unreadable — and then :func:`last_read_failure` says why."""
    _read_failure.why = ""
    try:
        r = _c().get(f"/sessions/{sid}/snapshot",
                     params={"encoding": "utf8", "render": render}, timeout=timeout)
        if r.status_code != 200:
            _read_failure.why = f"non-200 ({r.status_code})"
            return ""
        return r.json().get("bytes", "")
    except httpx.TimeoutException:
        _read_failure.why = f"timed out after {timeout:g} s"
        return ""
    except httpx.HTTPError as exc:
        _read_failure.why = f"unreachable ({type(exc).__name__})"
        return ""


def snapshot_checked(sid: str, timeout: float = _DEFAULT_TIMEOUT,
                     render: str = "screen", tail_rows: Optional[int] = None,
                     guard: bool = False) -> Optional[str]:
    """Like :func:`snapshot`, but an UNREADABLE screen is ``None`` — never ``""``.

    ``snapshot`` answers ``""`` both for a pane whose screen really is blank and for a read that
    failed (ptyd unreachable, a timeout, a non-200). A caller that must not act on a screen it did
    not see — the send funnel's pop-up guard, which refuses an automated keystroke it cannot check —
    needs the difference: ``""`` = read, and blank; ``None`` = not read (added 2026-11-12, train run
    2026-11-12_0002, audit rework #2). ``tail_rows``: ask ptyd for only the screen's last rows of
    text (an older ptyd ignores it and answers the whole screen — the caller cuts it the same way)."""
    _read_failure.why = ""
    _snapshot_meta.output_seq = None
    _snapshot_meta.guard = None
    params = {"encoding": "utf8", "render": render}
    if tail_rows:
        params["tail_rows"] = int(tail_rows)
    if guard:
        params["guard"] = 1
    try:
        r = _c().get(f"/sessions/{sid}/snapshot", params=params, timeout=timeout)
        if r.status_code != 200:
            _read_failure.why = f"non-200 ({r.status_code})"
            return None
        body = r.json()
    except httpx.TimeoutException:
        _read_failure.why = f"timed out after {timeout:g} s"
        return None
    except httpx.TransportError as exc:
        _read_failure.why = f"unreachable ({type(exc).__name__})"
        return None
    except Exception as exc:  # noqa: BLE001 — any failure to read is "not read", never "blank"
        _read_failure.why = f"error ({type(exc).__name__})"
        return None
    out = body.get("bytes") if isinstance(body, dict) else None
    if not isinstance(out, str):
        _read_failure.why = "a reply with no screen in it"
        return None
    seq = body.get("output_seq")
    _snapshot_meta.output_seq = seq if isinstance(seq, int) else None
    g = body.get("guard")
    _snapshot_meta.guard = dict(g) if isinstance(g, dict) else None
    return out


#: Why the last :func:`snapshot_checked` on THIS thread could not read a screen (the pop-up
#: log's ``read-failed: timed out after 5 s`` / ``unreachable`` / ``non-200``).
_read_failure = threading.local()


#: The OUTPUT REVISION (ptyd's ring seq) of the screen this thread's last
#: :func:`snapshot_checked` answered — ``None`` when it failed or ptyd does not say.
_snapshot_meta = threading.local()


def last_output_seq():
    """The output revision of this thread's last :func:`snapshot_checked` screen (``None``: not
    known) — what an engine finishing its own send ties its Enter to (``expect.output_seq``)."""
    return getattr(_snapshot_meta, "output_seq", None)


def last_snapshot_guard() -> Optional[dict]:
    """The GUARD SCREEN ptyd kept for this thread's last ``guard`` snapshot — ``{total, cols,
    rows}`` — or ``None`` (not asked for, failed, or a ptyd older than the ``exact`` screen
    check)."""
    g = getattr(_snapshot_meta, "guard", None)
    return dict(g) if isinstance(g, dict) else None


def last_read_failure() -> str:
    """Why this thread's last :func:`snapshot_checked` answered ``None`` (``""`` if it did not)."""
    return str(getattr(_read_failure, "why", "") or "")


def snapshot_bytes(sid: str, timeout: float = 15.0) -> bytes:
    """The session's full raw ring as BYTES (b64 transport, no utf8-lossy replace).

    The scrollback reconstruction parses escape sequences, so it needs the exact
    byte stream, not the utf8/errors=replace text ``snapshot()`` returns. Longer
    default timeout: a full ring is up to 2 MB (~2.7 MB base64). b'' if gone.
    """
    try:
        r = _c().get(f"/sessions/{sid}/snapshot",
                     params={"encoding": "b64", "render": "raw"}, timeout=timeout)
        if r.status_code != 200:
            return b""
        return base64.b64decode(r.json().get("bytes", ""))
    except httpx.HTTPError:
        return b""


def input_log(sid: str, after: int = 0) -> Optional[dict]:
    """The session's committed INPUT ledger after seq ``after`` — the read half of the
    direct-terminal consumer (``chat_history/ledger_consumer.py``).

    Where ``snapshot()`` answers "what did this pane show", this answers "what did somebody
    actually submit into it", with ptyd's per-session sequence as the identity:
    ``{ok, seq, first_seq, gap, session_started_at, events:[{seq, source, at, text,
    mixed?, sources?}]}``. ``gap`` is how many events after ``after`` the ledger's retention
    already discarded — reported explicitly because a short answer and a complete one look
    identical, and the consumer must never read a retention hole as "the operator said
    nothing".

    CHECKED, like ``list_sessions_checked``: returns ``None`` when the answer cannot be
    trusted as the truth about the ledger — unreachable, non-200 (a gone session included),
    a body that is not valid JSON, a missing/mistyped ``events`` list or counter, or ANY
    event without a usable ``seq``. A consumer that treated a transport failure or a
    half-parsable body as "no new input" would silently skip turns the operator really
    sent; ``None`` makes the caller skip the TICK instead, so the next poll re-reads from
    the same checkpoint. A real empty ledger is a well-formed body with ``events: []``.
    """
    try:
        r = _c().get(f"/sessions/{sid}/input_log", params={"after": int(after or 0)})
        if r.status_code != 200:
            return None
        body = r.json()
        if not isinstance(body, dict) or body.get("ok") is not True:
            return None
        events = body.get("events")
        if not isinstance(events, list):
            return None
        for key in ("seq", "first_seq", "gap"):
            if not isinstance(body.get(key), int):
                return None
        if body.get("session_started_at") in (None, ""):
            return None
        for e in events:
            if not isinstance(e, dict) or not isinstance(e.get("seq"), int):
                return None                     # one unusable event taints the whole answer
            if not isinstance(e.get("text"), str) or not isinstance(e.get("source"), str):
                return None
        return body
    except Exception:  # noqa: BLE001 — any failure here must degrade to None, never raise
        return None


# ---- writes ----------------------------------------------------------------
def input(sid: str, data: bytes, source: str | None = None, atomic: bool = False,
          line_guard: str = "", expect: Optional[dict] = None) -> dict:
    """Write raw bytes to the session's PTY (the keystroke path).

    ptyd now reports what actually landed ({ok, written, dropped}): a PTY master
    accepts only what its kernel buffer holds, so a long message into a child that
    isn't reading can be placed only in part. `ok` is False when ANY byte was
    dropped — a truncated briefing must not be reported as sent (and its Enter must
    not follow it). Older ptyd builds answer a bare {"ok": true}; .get("ok", True)
    keeps them working.

    ``source`` DECLARES that these bytes are a human message, for ptyd's input ledger
    (pty_terminal/ptyd/input_ledger.py). It is deliberately opt-in: this endpoint is also how
    crew briefings, conveyor setup, ``/model`` and loop-engine commands reach a pane, and filing
    those as things a person typed would be worse than not recording them at all. Only the Live
    Sessions composer passes ``observatory_sendbox``; everything else passes nothing and is
    recorded nowhere.

    ``atomic`` declares that these bytes are ONE composer message rather than keystrokes, so its
    embedded newlines stay text and it ends at its trailing submit. Keystrokes — the Enter that
    submits the message a moment later, control keys, menu answers — leave it False and get
    line-editor semantics. Only the sender knows which it is; ptyd cannot tell from the bytes.
    """
    try:
        payload = {"data_b64": base64.b64encode(data).decode("ascii")}
        if source:
            payload["source"] = str(source)
        if atomic:
            payload["atomic"] = True
        if line_guard:
            # conditional on the shared line editor (ptyd session._line_guard_refusal);
            # an older ptyd ignores the field and does not echo it back
            payload["line_guard"] = str(line_guard)
        if expect:
            # the ``exact`` guard's terms (the pending line's digest and the submitted-line count
            # the caller checked) — see ptyd session._line_guard_refusal
            payload["expect"] = dict(expect)
        r = _c().post(f"/sessions/{sid}/input", json=payload, timeout=_INPUT_TIMEOUT)
        if r.status_code == 404:
            return {"ok": False, "error": "no such session"}
        if r.status_code != 200:
            return {"ok": False, "error": f"ptyd input HTTP {r.status_code}"}
        try:
            body = r.json()
        except ValueError:
            return {"ok": True}
        out = {"ok": bool(body.get("ok", True)),
               "written": body.get("written"), "dropped": body.get("dropped")}
        # ptyd's COMMITTED input-ledger identity travels with the result, unreduced. Dropping it
        # here is what left the durable turn with no link to the delivery that produced it: the
        # caller would then have to rejoin the two by text or ordinal, which is precisely the
        # guessing this design removes. `input_events` is the authority — a write with no
        # committed event submitted nothing, whatever `ok` says.
        for key in ("input_seq", "input_events", "session_started_at", "line_guard",
                    "refused", "why", "pending_chars", "pending_sources", "pending_digest"):
            if body.get(key) is not None:
                out[key] = body[key]
        if body.get("refused") and body.get("refused") != "pending_line" and body.get("why"):
            # the exact guard's own reasons (the screen changed, a malformed spec, a write that
            # would block): ptyd says which, in its own words
            out["error"] = f"ptyd refused the write ({body.get('refused')}): {body.get('why')}"
            return out
        if body.get("refused"):
            out["error"] = (f"ptyd refused the write: the terminal line already holds "
                            f"{body.get('pending_chars')} unsent character(s) from "
                            f"{', '.join(body.get('pending_sources') or []) or 'another writer'}")
            return out
        if not out["ok"]:
            out["error"] = (f"ptyd dropped {body.get('dropped')} of "
                            f"{len(data)} bytes (pty buffer full)")
        return out
    except httpx.HTTPError as e:
        return {"ok": False, "error": str(e)}


def spawn(argv: list[str], cwd: str, env: Optional[dict] = None,
          label: Optional[str] = None, cols: int = 80, rows: int = 24,
          transcript_path: Optional[str] = None) -> dict:
    """Spawn a new PTY child (claude/codex/bash/…). Returns ptyd's session info."""
    body: dict = {"argv": argv, "cwd": cwd, "cols": cols, "rows": rows}
    if env is not None:
        body["env"] = env
    if label is not None:
        body["label"] = label
    if transcript_path is not None:
        body["transcript_path"] = transcript_path
    try:
        r = _c().post("/sessions", json=body)
    except httpx.HTTPError as e:
        raise PtydUnavailable(str(e)) from e
    if r.status_code == 201:
        return r.json()
    raise PtydUnavailable(f"spawn failed ({r.status_code}): {r.text}")


def kill(sid: str, force: bool = False) -> dict:
    try:
        r = _c().delete(f"/sessions/{sid}", params={"force": 1} if force else None)
        if r.status_code == 404:
            return {"ok": False, "error": "no such session"}
        return {"ok": r.status_code == 200}
    except httpx.HTTPError as e:
        return {"ok": False, "error": str(e)}


def resize(sid: str, cols: int, rows: int) -> dict:
    try:
        r = _c().post(f"/sessions/{sid}/resize", json={"cols": cols, "rows": rows})
        return {"ok": r.status_code == 200}
    except httpx.HTTPError as e:
        return {"ok": False, "error": str(e)}
