"""
PtySession — one real PTY-backed child process.

Owns: the master fd, the child pid, a bounded ring buffer of recent output (for
instant attach/redraw), and a set of live subscribers (asyncio queues) that
receive output bytes as they arrive.

Scope: spawn / read / write / resize / kill — nothing about layouts or
multiplexing. The SessionManager owns the
collection; this owns a single PTY.

Resource safety (the box has 0 swap, see PLAN.md): the ring buffer is hard-capped
(default 2 MB, keep-newest) and each subscriber queue is bounded (drop-oldest), so
a stalled browser tab or a chatty process can never grow memory without bound.
"""

from __future__ import annotations

import hashlib
import re

import asyncio
import errno
import logging
import os
import time

from .input_ledger import InputLedger
from .platform import NOT_EXITED, make_pty_backend

log = logging.getLogger("ptyd.session")

# Keep the newest N bytes of output per session for redraw-on-attach.
DEFAULT_RING_BYTES = 2 * 1024 * 1024  # 2 MB
# Bound each live subscriber's queue; on overflow we drop the OLDEST chunk so a
# slow client degrades (loses scrollback) instead of pinning memory.
SUBSCRIBER_MAXLEN = 2048
READ_CHUNK = 65536

# ---- write path -------------------------------------------------------------
# A PTY master's kernel buffer is SMALL (~4-64 KB; writes effectively chunk at
# ~4 KB) and it only drains as fast as the child reads. A single os.write() of a
# multi-KB briefing therefore does a PARTIAL write (returns < len(data)) or, when
# the child isn't reading, raises EAGAIN — so the old
#     try: os.write(fd, data)
#     except OSError: pass
# dropped the tail of every long message, and the WHOLE message when the buffer
# was full, with zero trace. Both are silent data loss into a live agent's stdin.
#
# The fix: hand the kernel one chunk at a time, honour the returned count, and
# wait for writability before retrying the remainder, up to a deadline. If we
# still can't place it all, we say so (WARNING + a dropped count) instead of
# pretending the send worked.
WRITE_CHUNK = 4096
DEFAULT_WRITE_DEADLINE = float(os.environ.get("PTYD_WRITE_DEADLINE", "10"))
# Longest single wait for the fd to become writable; we re-check the deadline
# (and the child's liveness) between waits rather than parking on one long select.
_WRITE_POLL_SLICE = 0.25


def set_winsize(fd: int, rows: int, cols: int) -> None:
    """Resize the PTY master; the kernel propagates to the slave.

    Kept as a module-level function because it is part of ptyd's public API
    (``from ptyd import set_winsize``). The ioctl itself moved to the OS backend
    (train card W4) — this delegates to the dispatch.
    """
    make_pty_backend().set_winsize(fd, rows, cols)


def _infer_agent_kind(argv: list[str]) -> str:
    """claude / codex / shell, from the executable basename."""
    if not argv:
        return "shell"
    exe = os.path.basename(argv[0]).lower()
    if "claude" in exe:
        return "claude"
    if "codex" in exe:
        return "codex"
    return "shell"


# Only these env keys are surfaced in info() (transcript resolution needs them).
# We deliberately do NOT expose the full env over the API to avoid leaking secrets
# (API keys etc.) — the observatory's /proc fallback covers anything else.
_INFO_ENV_KEYS = (
    "CLAUDE_CONFIG_DIR", "CODEX_HOME", "HOME",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
)


#: The most output an ``exact`` commit brings its guard screen up to date with (more: refused).
GUARD_DELTA_MAX = 256 * 1024
#: At most this many busy status rows (row indices) in one ``expect.screen`` (``volatile``).
GUARD_VOLATILE_MAX = 16

# A CLI's BUSY STATUS ROW, by ptyd's OWN fixed grammar — nothing a caller sends is ever run as a
# pattern (audit rework #6). The WHOLE row must parse (audit rework #7):
#
#     <indent> <spinner> <gap> <head> ( <field> <sep> <field> … )
#
# where every field is one of the CLI's own status fields — an elapsed time (``32m 10s``), a token
# counter (``↓ 2.3k tokens``), ``esc to interrupt`` / ``esc to cancel``, ``ctrl+c: cancel`` — and
# the separators are ``·`` ``•`` ``,``. Its SKELETON abstracts ONLY the genuine moving parts: the
# spinner frame, the number (and arrow) of a counter, an elapsed time, and the head when it is
# claude's rotating verb (ONE capitalised word ending in an ellipsis — codex's ``Working`` stays
# literal). Everything else — the head's text, any digit in it, every separator, the field order —
# is literal. A row that does not parse is not a busy row: a listed row that was not one may not
# change at all, and one that stops parsing at the commit is refused.
_BUSY_SPIN = "⠀-⣿✻✽✶✳✢✺✹✸*•◐-◓"
_BUSY_ROW_RE = re.compile(
    rf"(?P<indent> {{0,16}})[{_BUSY_SPIN}](?P<gap> {{1,4}})"
    r"(?P<head>[^\s()][^()]{0,159}?)(?P<sp> {0,4})\((?P<fields>[^()]{1,240})\)")
_BUSY_VERB_RE = re.compile(r"[A-Z][a-z]{1,30}(?:…|\.\.\.)")
_BUSY_SEP_RE = re.compile(r"( {0,3}[·•,] {0,3})")
_BUSY_TIME_RE = re.compile(r"\d{1,6}(?:\.\d{1,3})?(?:ms|s|m|h)(?: \d{1,6}(?:ms|s|m|h)){0,2}")
_BUSY_COUNT_RE = re.compile(r"[↑↓] ?\d{1,9}(?:[.,]\d{1,9}){0,2}k? tokens")
_BUSY_MARK_RE = re.compile(r"esc to (?:interrupt|cancel)|ctrl\+c: ?cancel", re.I)
# OpenCode's busy FOOTER (audit rework #8), as captured (tests/fixtures/screens/composer/
# opencode_composer_300rows_after_submit.txt, its last row):
#
#     ⬝⬝⬝⬝⬝■■■  esc interrupt        tab agents  ctrl+p commands    • OpenCode 1.18.18
#
# Its ONLY moving part is the spinner BAR — a fixed number of square glyphs, one lit run sweeping
# along it. The skeleton keeps the bar's length; the glyphs' order is abstracted; everything after
# the bar — `esc interrupt` and the rest of the footer — is literal.
_BUSY_BAR_RE = re.compile(
    r"(?P<indent> {0,16})(?P<bar>[\u2b1d\u25a0\u25aa\u25ab\u25ac]{4,16})"
    r"(?P<rest> {1,4}esc interrupt(?: {2,}[^\n]{1,900})?)")


def busy_skeleton(row: str):
    """``row``'s skeleton when it is a busy STATUS row by the grammar above — the same busy row
    with only its moving parts changed has the same skeleton — else ``None``."""
    t = str(row or "").rstrip()
    if len(t) > 1000:
        return None
    bar = _BUSY_BAR_RE.fullmatch(t)
    if bar:
        return (f"{bar.group('indent')}\u27e8bar\u00d7{len(bar.group('bar'))}\u27e9"
                f"{bar.group('rest')}")
    m = _BUSY_ROW_RE.fullmatch(t)
    if not m:
        return None
    inner = m.group("fields")
    core = inner.strip(" ")
    lead, trail = inner[:len(inner) - len(inner.lstrip(" "))], inner[len(inner.rstrip(" ")):]
    if not core:
        return None
    out, kinds = [], set()
    for k, piece in enumerate(_BUSY_SEP_RE.split(core)):
        if k % 2:                                    # a separator: literal
            out.append(piece)
        elif _BUSY_TIME_RE.fullmatch(piece):
            out.append("⟨time⟩")
            kinds.add("time")
        elif _BUSY_COUNT_RE.fullmatch(piece):
            out.append("⟨count⟩ tokens")
        elif _BUSY_MARK_RE.fullmatch(piece):
            out.append(piece)                        # literal
            kinds.add("mark")
        else:
            return None                              # not one of the CLI's own fields
    if kinds != {"time", "mark"}:
        return None
    head = m.group("head")
    head = "⟨verb⟩" if _BUSY_VERB_RE.fullmatch(head) else head
    return (f"{m.group('indent')}◆{m.group('gap')}{head}{m.group('sp')}"
            f"({lead}{''.join(out)}{trail})")


def busy_row(row: str) -> bool:
    """``row`` is a busy STATUS row by ptyd's own grammar (:func:`busy_skeleton`)."""
    return busy_skeleton(row) is not None


def row_skeleton(row: str) -> str:
    """A busy row's skeleton; any other row as it reads (literal, trailing blanks dropped)."""
    sk = busy_skeleton(row)
    return sk if sk is not None else "⟨literal⟩" + str(row or "").rstrip()


_SPEC_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_SPEC_ROW_RE = re.compile(r"[0-9]{1,5}")


def _spec_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


#: The line guards this ptyd applies (``_line_guard_refusal``); advertised in ``input_pending``.
LINE_GUARDS = ("empty", "own", "exact")

class PtySession:
    def __init__(
        self,
        session_id: str,
        argv: list[str],
        cwd: str,
        env: dict[str, str] | None = None,
        cols: int = 80,
        rows: int = 24,
        ring_bytes: int = DEFAULT_RING_BYTES,
        label: str | None = None,
        transcript_path: str | None = None,
    ) -> None:
        # The OS PTY primitives (spawn / winsize / read / write / wait / reap). Resolved
        # through the ONE dispatch point (train card W4); on Linux and macOS this is the
        # pty.fork backend ptyd has always used.
        self._pty = make_pty_backend()
        self.id = session_id
        self.argv = argv
        self.cwd = cwd
        self.cols = cols
        self.rows = rows
        self.label = label or (argv[0] if argv else session_id)
        self.created_at = time.time()
        self.last_activity = self.created_at
        # Set when a CLIENT asked for this session to end (DELETE /sessions/{id}), so a reader
        # can tell "somebody closed it" from "the process died on its own" once alive is false.
        self.close_requested_at: float | None = None
        # Agent kind inferred from argv[0] (claude/codex/shell) — lets the
        # observatory pick the right transcript reader without a /proc walk.
        self.agent_kind = _infer_agent_kind(argv)
        # Optional transcript path, supplied by the spawner (the observatory derives
        # it); None → the observatory falls back to its /proc-based resolution.
        self.transcript_path = transcript_path

        # The INPUT ledger, beside the output ring: what a person SENT, recorded where it crosses
        # into the PTY (see input_ledger.py). The output ring answers "what did the pane show";
        # this answers "what did somebody type", which no rendering can be trusted to say.
        self._input_ledger = InputLedger()
        # Serialises the WHOLE input transaction (write -> assemble the delivered prefix ->
        # commit). Without it two concurrent writers interleave: A stages, B stages, A FAILS, B
        # commits — and the ledger holds "AB" though only B was delivered.
        self._input_lock = asyncio.Lock()

        self._ring = bytearray()
        self._ring_cap = ring_bytes
        self._subscribers: set[asyncio.Queue[bytes | None]] = set()
        # Monotonic output counter + a tiny per-mode render cache. The board poller
        # hits /snapshot?render=screen for every session on every cycle; rendering an
        # unchanged ring through pyte each time pegged the daemon. Cache keyed by this
        # seq (+ cols/rows) so polling an idle session re-uses the last render for free.
        self._ring_seq = 0
        #: bytes ever appended to the ring (an absolute output position, never reset)
        self._ring_total = 0
        #: the GUARD SCREEN of the last ``guard`` snapshot (card send-gate-finish-the-train-s-own-
        #: send): its pyte screen and stream, the output position it was rendered at, the bytes fed
        #: since, its geometry — brought up to date at an ``exact`` commit by the new bytes only
        self._guard: dict | None = None
        self._render_cache: dict[str, tuple] = {}

        self.pid: int | None = None
        self.master_fd: int | None = None
        self.exit_code: int | None = None
        self._started = False
        self._reader_added = False
        # Serialises write_async callers (see the write path below). asyncio.Lock
        # binds to the running loop on first use, so constructing it off-loop
        # (SessionManager.spawn can run in a worker thread) is safe.
        self._write_lock = asyncio.Lock()
        self._last_write_error: OSError | None = None

        # Build the child environment. Start from the caller-provided env (the
        # daemon passes a controlled base), force a sane TERM so TUIs render.
        base = dict(env) if env is not None else dict(os.environ)
        base.setdefault("TERM", "xterm-256color")
        base.setdefault("COLORTERM", "truecolor")
        base["PYTY_SESSION_ID"] = session_id
        self.env = base

    # ---- lifecycle -------------------------------------------------------

    def start(self) -> None:
        """Fork a child attached to a new PTY and exec argv. Parent keeps master_fd."""
        if self._started:
            raise RuntimeError("session already started")
        self._started = True

        pid, master_fd = self._pty.spawn(self.argv, self.cwd, self.env)

        # ---- parent ----
        self.pid = pid
        self.master_fd = master_fd
        # Non-blocking master so the asyncio read callback never stalls the loop.
        self._pty.set_nonblocking(master_fd)
        self._pty.set_winsize(master_fd, self.rows, self.cols)

    def attach_reader(self, loop: asyncio.AbstractEventLoop) -> None:
        """Register the master with the event loop (call once, from its loop thread).

        POSIX keeps the original ``add_reader`` path. Windows' ConPTY endpoint is a
        blocking kernel pipe, and ProactorEventLoop deliberately has no add_reader;
        that backend supplies a reader thread which posts byte chunks back to this loop.
        """
        if self._reader_added or self.master_fd is None:
            return
        # Remember WHICH fd we registered AND on which loop: reap() may run in an
        # executor thread (DELETE ?force=1 -> asyncio.to_thread(manager.remove)) and
        # must be able to hand the deregister+close to THIS loop. _registered_fd also
        # lets _on_readable self-heal a stale registration (2026-06-11: a stale reader
        # crash-looped AssertionError at ~4.4 MB/s into ptyd_suite.log until disk-full).
        self._loop = loop
        self._registered_fd = self.master_fd
        if self._pty.asyncio_fd:
            loop.add_reader(self.master_fd, self._on_readable, loop)
        else:
            endpoint = self.master_fd

            def on_data(data: bytes) -> None:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._on_backend_data, loop, data)

            def on_eof() -> None:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._on_eof, loop)

            self._pty.start_reader(endpoint, on_data, on_eof)
        self._reader_added = True

    def _on_backend_data(self, loop: asyncio.AbstractEventLoop, data: bytes) -> None:
        """Consume one chunk delivered by a non-fd backend reader."""
        if self.master_fd is None or not data:
            return
        self.last_activity = time.time()
        self._append_ring(data)
        self._broadcast(data)

    def _on_readable(self, loop: asyncio.AbstractEventLoop) -> None:
        if self.master_fd is None:
            # Stale registration (fd was closed elsewhere, e.g. reap()):
            # deregister and stop — NEVER raise in a loop callback (it would
            # fire again next tick, forever).
            stale = getattr(self, "_registered_fd", None)
            if stale is not None:
                try:
                    loop.remove_reader(stale)
                except Exception:
                    pass
            self._reader_added = False
            return
        try:
            data = self._pty.read(self.master_fd, READ_CHUNK)
        except BlockingIOError:
            return
        except OSError:
            # Slave closed (child exited) — EIO on Linux.
            data = b""
        if not data:
            self._on_eof(loop)
            return
        self._on_backend_data(loop, data)

    def _on_eof(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._reader_added and self.master_fd is not None:
            if self._pty.asyncio_fd:
                try:
                    loop.remove_reader(self.master_fd)
                except Exception:
                    pass
            else:
                self._pty.stop_reader(self.master_fd)
            self._reader_added = False
        self.reap()
        # Signal every subscriber that the stream is finished.
        for q in list(self._subscribers):
            self._safe_put(q, None)

    # ---- output fan-out --------------------------------------------------

    def _append_ring(self, data: bytes) -> None:
        self._ring.extend(data)
        # (getattr: a session built bare — PtySession.__new__, as ring tests do — counts from 0)
        self._ring_total = getattr(self, "_ring_total", 0) + len(data)
        if len(self._ring) > self._ring_cap:
            del self._ring[: len(self._ring) - self._ring_cap]
        self._ring_seq += 1  # invalidates the render cache (new output)

    def ring_total(self) -> int:
        """Bytes ever appended to the output ring — an absolute output position."""
        return self._ring_total

    def set_guard_screen(self, screen, stream, total: int, cols: int, rows: int,
                         display, look: str = "") -> None:
        """Keep the GUARD SCREEN a ``guard`` snapshot was rendered from (``total``: the output
        position of the bytes it holds; ``display``: the renderer's tolerant line reader;
        ``look``: the text that snapshot answered — its busy rows are judged against it)."""
        self._guard = {"screen": screen, "stream": stream, "origin": int(total),
                       "fed": int(total), "cols": int(cols), "rows": int(rows),
                       "display": display, "look": str(look or "").split("\n")}

    def _screen_spec(self, spec):
        """``expect.screen`` checked FIELD BY FIELD on its raw types before anything is converted
        (audit rework #7): ``((total, cols, rows, max_row, {row: digest}, [row, …]), None)``, or
        ``(None, why)`` — a malformed spec, refused with zero bytes. ``total``/``cols``/``rows``/
        ``max_row`` integers (never bools) in range; ``rows_digest`` an object of row-number keys
        to SHA-256 hex digests; ``volatile`` (optional) a list of row numbers; every row on this
        screen."""
        def bad(what: str):
            return None, f"a malformed screen spec ({what})"
        if not isinstance(spec, dict):
            return bad("not an object")
        for key in ("total", "cols", "rows", "max_row"):
            if not _spec_int(spec.get(key)):
                return bad(f"{key} must be an integer")
        total, cols, rows, top = spec["total"], spec["cols"], spec["rows"], spec["max_row"]
        if total < 0 or not (1 <= cols <= 10000 and 1 <= rows <= 10000):
            return bad("its origin or geometry is out of range")
        if not -1 <= top < self.rows:
            return bad("max_row must be a row on this screen")
        raw_digests = spec.get("rows_digest")
        if not isinstance(raw_digests, dict) or len(raw_digests) > self.rows:
            return bad("rows_digest must be an object of row numbers")
        digests = {}
        for key, digest in raw_digests.items():
            if not (isinstance(key, str) and _SPEC_ROW_RE.fullmatch(key)
                    and isinstance(digest, str) and _SPEC_DIGEST_RE.fullmatch(digest)):
                return bad("rows_digest must map row numbers to SHA-256 digests")
            if not 0 <= int(key) < self.rows:
                return bad("rows_digest names a row that is not on this screen")
            digests[int(key)] = digest
        volatile = spec.get("volatile", [])
        if not isinstance(volatile, list) or len(volatile) > GUARD_VOLATILE_MAX:
            return bad("volatile must be a list of row numbers")
        for k in volatile:
            # nothing a caller sends is run: rows are row NUMBERS on this screen, nothing else
            if not (_spec_int(k) and 0 <= k < self.rows):
                return bad("volatile must be a list of row numbers on this screen")
        return (total, cols, rows, top, digests, list(volatile)), None

    def _guard_screen_refusal(self, spec: dict):
        """Why the screen is no longer the one the caller decided on (``None``: it still is).

        The guard screen is brought up to date with ONLY the output since the caller's look (fed
        on this loop, no await), then the rows the caller listed (``rows_digest``: the rows it
        decided on — its status rows left out) must read exactly as they did, nothing may have
        appeared below its last row of text (``max_row``), and the geometry must be the same."""
        import hashlib
        parsed, why = self._screen_spec(spec)
        if parsed is None:
            return why
        total, cols, rows, top, digests, volatile = parsed
        g = self._guard
        if g is None or g["origin"] != total:
            return "no guard screen for that look (another look replaced it)"
        if (self.cols, self.rows) != (cols, rows) or (g["cols"], g["rows"]) != (cols, rows):
            return "the pane was resized since the look"
        delta = self._ring_total - g["fed"]
        if delta < 0 or delta > len(self._ring) or delta > GUARD_DELTA_MAX:
            return "too much output since the look"
        if delta:
            try:
                g["stream"].feed(bytes(self._ring[-delta:]))
            except Exception:  # noqa: BLE001 — a screen it cannot follow is a changed screen
                self._guard = None
                return "the output since the look could not be rendered"
            g["fed"] = self._ring_total
        try:
            lines = [ln.rstrip() for ln in g["display"](g["screen"])]
        except Exception:  # noqa: BLE001
            return "the screen could not be read at the commit"
        for k, digest in digests.items():
            now = lines[k] if k < len(lines) else ""
            if hashlib.sha256(now.encode("utf-8", "surrogatepass")).hexdigest() != digest:
                return f"screen row {k + 1} changed since the look"
        look = g.get("look") or []
        for k in volatile:
            was = look[k].rstrip() if k < len(look) else ""
            now = lines[k] if k < len(lines) else ""
            was_sk = busy_skeleton(was)
            if was_sk is None:
                # not a busy row by ptyd's own grammar: it may not change at all
                if now != was:
                    return f"screen row {k + 1} changed since the look"
                continue
            if busy_skeleton(now) != was_sk:
                # a row left out of the digests is NOT a free row: it must still be THAT busy
                # status line, only its moving parts changed — a choice drawn over any other
                # part of it (its verb included, when that does not rotate) is refused
                return f"screen row {k + 1} is no longer the busy status line it was"
        if any(ln.strip() for ln in lines[top + 1:]):
            return "something appeared below the screen's last row of text since the look"
        return None

    def ring_seq(self) -> int:
        """Monotonic counter bumped on every output append — the render-cache key."""
        return self._ring_seq

    def render_cache_get(self, mode: str, cols: int, rows: int, seq: int):
        """Return the cached render for (mode, cols, rows) if still valid, else None."""
        v = self._render_cache.get(mode)
        if v is not None and v[0] == (seq, cols, rows):
            return v[1]
        return None

    def render_cache_put(self, mode: str, cols: int, rows: int, seq: int, text: str) -> None:
        self._render_cache[mode] = ((seq, cols, rows), text)

    def snapshot(self) -> bytes:
        """Current ring contents — what a fresh attach replays to redraw."""
        return bytes(self._ring)

    def _broadcast(self, data: bytes) -> None:
        for q in list(self._subscribers):
            self._safe_put(q, data)

    @staticmethod
    def _safe_put(q: "asyncio.Queue[bytes | None]", item: bytes | None) -> None:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            # Drop oldest to make room — bounded memory beats perfect scrollback.
            try:
                q.get_nowait()
            except Exception:
                pass
            try:
                q.put_nowait(item)
            except Exception:
                pass

    def subscribe(self) -> "asyncio.Queue[bytes | None]":
        q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=SUBSCRIBER_MAXLEN)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: "asyncio.Queue[bytes | None]") -> None:
        self._subscribers.discard(q)

    def reap_stale_subscribers(self) -> int:
        """Evict subscriber queues that look orphaned (no live consumer).

        A live consumer drains its queue within milliseconds; an orphaned one
        (its handler coroutine gone) stays full forever because _broadcast keeps
        drop-oldest-ing into it. Drop full queues and send the EOF sentinel so any
        (improbably) still-live consumer also tears down. Returns the count dropped.

        Heuristic caveat: ``.full()`` can false-positive on a momentarily
        backlogged but live consumer of a very chatty pane (it would then get a
        spurious 'exit'). Safe as an OPERATOR-TRIGGERED one-shot (a real attach
        drains fast); do NOT wire into the unattended pruner without a
        full-streak / ws-liveness refinement.
        """
        dropped = 0
        for q in list(self._subscribers):
            if q.full():
                self._subscribers.discard(q)
                self._safe_put(q, None)
                dropped += 1
        return dropped

    # ---- control ---------------------------------------------------------

    # ---- input (the write path) -----------------------------------------
    #
    # Both entry points share one contract: drain `data` into the PTY master,
    # honouring short writes, and return {written, dropped, complete}. They never
    # raise and never silently discard — a drop is a WARNING with counts.
    #
    #   write()        blocking drain (select-based). For tests and sync callers.
    #   write_async()  the daemon's path: same drain, but it awaits fd writability
    #                  so a stalled child can never freeze the event loop.
    #
    # Ordering is the load-bearing property here: the house contract is that a pane
    # note is TWO writes (text, then a bare \r), and an Enter that overtakes its own
    # text submits a truncated prompt. write_async serialises per session on
    # _write_lock, so concurrent callers queue instead of interleaving chunks.

    def _write_result(self, sent: int, total: int, why: str = "") -> dict:
        dropped = total - sent
        if dropped > 0:
            log.warning(
                "session %s: WRITE DROPPED %d/%d bytes (wrote %d) — %s",
                self.id, dropped, total, sent, why or "pty master would not accept more",
            )
        return {"written": sent, "dropped": dropped, "complete": dropped == 0}

    def _write_now(self, data: bytes) -> dict:
        """ONE immediate, non-waiting write attempt (the ``exact`` guard's commit): all of ``data``
        or a verified zero bytes — never a wait for the write lock or for writability."""
        total = len(data)

        def none(code: str, why: str) -> dict:
            return {"written": 0, "dropped": total, "complete": False, "refused": code,
                    "why": why}
        if self.master_fd is None or self.exit_code is not None:
            return none("not_alive", "the session has ended")
        if self._write_lock.locked():
            return none("busy", "another write to this pane is in flight")
        if self._pty.blocking_write or total > WRITE_CHUNK:
            return none("unsupported", "this PTY cannot take the write without waiting")
        n = self._write_chunk(self.master_fd, memoryview(data), 0)
        if n <= 0:
            return none("would_block", "the PTY would block (its buffer is full)")
        self.last_activity = time.time()
        return self._write_result(n, total)

    def _write_chunk(self, fd: int, view: memoryview, sent: int) -> int:
        """One os.write of at most WRITE_CHUNK bytes.

        Returns bytes accepted (0 == the kernel buffer is full, caller should wait
        for writability), or -1 when the fd is gone for good (child exited/closed).
        """
        try:
            return self._pty.write(fd, view[sent:sent + WRITE_CHUNK])
        except (BlockingIOError, InterruptedError):
            return 0
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                return 0
            # EIO/EBADF/EPIPE: the slave is closed — the rest is unplaceable.
            self._last_write_error = e
            return -1

    async def deliver_input(self, data: bytes, source: str | None = None, *,
                            atomic: bool = False, line_guard: str = "",
                            expect: dict | None = None) -> dict:
        """Write `data` and record the human messages it ACTUALLY delivered — one transaction.

        The ordering is the correctness, and it is why there is no staging step: the ledger only
        ever sees the bytes the kernel accepted, so

          * a refused write records nothing and spends no sequence number, and
          * a PARTIAL write records the prefix that LANDED. If ``hel`` of ``hello`` physically
            reaches the child, those three characters are in the pane's line editor, and a later
            Enter must submit them. Rolling the whole write back would forget bytes the child
            already has, and the message would be recorded short or not at all.

        The per-session lock makes the whole thing serial. Two concurrent writers otherwise
        interleave — A stages, B stages, A fails, B commits — and the ledger records "AB" for a
        pane that only ever received B.

        Returns the write result plus ``input_events`` (the committed events, each with its seq)
        and ``input_seq`` (the session's highest). A ledger hiccup can never cost a keystroke:
        the write has already happened by then.
        """
        async with self._input_lock:
            refusal = self._line_guard_refusal(line_guard, source, len(data), expect)
            if refusal is not None:
                return refusal
            if line_guard == "exact":
                # NO AWAIT between the check and the bytes (audit rework #4): one immediate write
                # attempt on this loop — a PTY that would block, or another write in flight, is a
                # VERIFIED zero-byte refusal, never a wait during which the screen could change
                res = self._write_now(data)
                if not res.get("written"):
                    return {**res, "refused": res.get("refused") or "would_block",
                            "line_guard": line_guard, "input_events": [],
                            "input_seq": self._input_ledger.seq}
                self._guard = None                     # used: the next commit needs a new look
            else:
                res = await self.write_async(data)
            if line_guard:
                res = {**res, "line_guard": line_guard}
            events: list[dict] = []
            try:
                written = int(res.get("written") or 0)
                if written > 0:
                    msgs, *_prior_state = self._input_ledger.assemble(
                        data[:written], source, atomic=atomic,
                        truncated=written < len(data))
                    events = self._input_ledger.commit(msgs, source)
            except Exception:                                        # noqa: BLE001
                events = []
            return {**res, "input_events": events, "input_seq": self._input_ledger.seq}

    def _line_guard_refusal(self, line_guard: str, source, size: int,
                            expect: dict | None = None):
        """``line_guard`` makes a write conditional on the SHARED line editor,
        checked under the same lock every writer takes — so no precheck race:

          * ``"empty"`` — refuse unless nothing non-blank is pending (a Station
            message must never be appended to a draft someone else is typing);
          * ``"own"``   — refuse unless every pending character came from
            ``source`` (the Enter after that message must not submit keystrokes
            typed into the line in the meantime);
          * ``"exact"`` — refuse unless the pending line is EXACTLY the line the
            caller checked: ``expect["digest"]`` is :meth:`pending_digest` of it
            (every character, blanks included), ``expect["line"]`` is still the
            number of lines submitted so far (none went in since), every
            character of it, blanks too, came from ``source``, and — when
            ``expect["output_seq"]`` is given — the pane has printed NOTHING since
            the screen the caller decided on (``ring_seq``: a pop-up drawn after
            that look is output). An engine finishing its own send presses its one
            Enter only through this (card send-gate-finish-the-train-s-own-send): a
            space typed by someone else, an Enter that already went in, an edit, a
            screen that changed — refused, nothing written.

        A refusal writes NOTHING and says who holds the line."""
        if line_guard not in LINE_GUARDS:
            return None
        pending_sources = self._input_ledger.pending_sources()
        if line_guard == "empty" and not pending_sources:
            return None
        if line_guard == "own" and all(s == (source or "") for s in pending_sources):
            return None
        if line_guard == "exact":
            exp = expect if isinstance(expect, dict) else {}
            # raw types first, nothing converted (audit rework #7): a bool, a string, a float is
            # no line number — the line check then fails and nothing is written
            want_line = exp.get("line") if _spec_int(exp.get("line")) else -1
            out_ok = True
            if exp.get("output_seq") is not None:
                out_ok = (_spec_int(exp.get("output_seq"))
                          and exp.get("output_seq") == self.ring_seq())
            screen_why = None
            if "screen" in exp:
                screen_why = self._guard_screen_refusal(exp["screen"])
            if (isinstance(exp.get("digest"), str) and exp["digest"] == self.pending_digest()
                    and want_line == self._input_ledger.line
                    and all(s == (source or "") for s in self._input_ledger.pending_writers())):
                if out_ok and screen_why is None:
                    return None
                return {"written": 0, "dropped": size, "complete": False,
                        "refused": ("malformed_spec" if (screen_why or "").startswith(
                            "a malformed") else "screen_changed" if screen_why
                            else "output_changed"),
                        "why": screen_why or "the pane printed since the look",
                        "line_guard": line_guard,
                        "input_events": [], "input_seq": self._input_ledger.seq}
        pending = self._input_ledger.pending()
        return {"written": 0, "dropped": size, "complete": False,
                "refused": "pending_line", "line_guard": line_guard,
                "pending_chars": len(pending.strip(" \t\r\n")),
                "pending_sources": list(pending_sources),
                "input_events": [], "input_seq": self._input_ledger.seq}

    def pending_digest(self) -> str:
        """SHA-256 of the pending line EXACTLY as typed (blanks included) — never the text."""
        return hashlib.sha256(self._input_ledger.pending().encode("utf-8", "surrogatepass")
                              ).hexdigest()

    def input_pending(self) -> dict:
        """Read-only view of the unsubmitted line: size and writers, never a turn."""
        pending = self._input_ledger.pending()
        return {"pending_chars": len(pending.strip(" \t\r\n")),
                "pending_sources": list(self._input_ledger.pending_sources()),
                # the EXACT line (a digest, never the text) and the guards this ptyd applies —
                # an engine finishing its own send checks both before its one Enter
                "pending_digest": self.pending_digest(),
                "line_guards": list(LINE_GUARDS)}

    def input_seq(self) -> int:
        """The highest submitted-line seq this session has recorded (0 = none)."""
        return self._input_ledger.seq

    def input_line(self) -> int:
        """How many lines have been submitted to this session, by anyone (InputLedger.line)."""
        return self._input_ledger.line

    def input_machine_since(self, after_line: int = 0) -> list[dict]:
        """Machine-only submitted lines after ``after_line`` (InputLedger.machine_since)."""
        return self._input_ledger.machine_since(after_line)

    def input_since(self, after_seq: int = 0) -> list[dict]:
        """Submitted-line events after `after_seq` (read-only; see InputLedger.since)."""
        return self._input_ledger.since(after_seq)

    def input_first_seq(self) -> int:
        """Oldest seq still retained (0 = none) — the reader's window floor."""
        return self._input_ledger.first_seq

    def input_gap_after(self, after_seq: int = 0) -> int:
        """Submitted messages after `after_seq` that retention discarded unread (0 = none)."""
        return self._input_ledger.gap_after(after_seq)

    def write(self, data: bytes, deadline: float | None = None) -> dict:
        """Blocking drain of `data` into the PTY. Returns {written, dropped, complete}."""
        total = len(data)
        if total == 0:
            return {"written": 0, "dropped": 0, "complete": True}
        if self.master_fd is None or self.exit_code is not None:
            return self._write_result(0, total, "session is not alive")
        budget = DEFAULT_WRITE_DEADLINE if deadline is None else float(deadline)
        end = time.monotonic() + budget
        view = memoryview(data)
        self._last_write_error = None
        sent = 0
        while sent < total:
            fd = self.master_fd
            if fd is None or self.exit_code is not None:
                return self._write_result(sent, total, "session died mid-write")
            n = self._write_chunk(fd, view, sent)
            if n > 0:
                sent += n
                self.last_activity = time.time()
                continue
            if n < 0:
                return self._write_result(sent, total, f"pty closed ({self._last_write_error})")
            remaining = end - time.monotonic()
            if remaining <= 0:
                return self._write_result(
                    sent, total, f"deadline exceeded after {budget:.1f}s (child not reading)")
            try:
                self._pty.wait_writable(fd, min(_WRITE_POLL_SLICE, remaining))
            except (OSError, ValueError):
                return self._write_result(sent, total, "pty fd went away while waiting")
        return self._write_result(sent, total)

    async def write_async(self, data: bytes, deadline: float | None = None) -> dict:
        """Drain `data` into the PTY without blocking the event loop.

        Same contract as write(), but the waits are awaited (loop.add_writer) and
        the loop keeps serving other sessions while a busy child catches up.
        """
        total = len(data)
        if total == 0:
            return {"written": 0, "dropped": 0, "complete": True}
        if self.master_fd is None or self.exit_code is not None:
            return self._write_result(0, total, "session is not alive")
        budget = DEFAULT_WRITE_DEADLINE if deadline is None else float(deadline)
        end = time.monotonic() + budget
        # Serialise writers so two overlapping sends can't interleave their chunks
        # (the text/\r pane-note contract depends on it). The lock wait comes out of
        # the same deadline budget — a caller stuck behind a stalled write learns it.
        try:
            await asyncio.wait_for(
                self._write_lock.acquire(),
                timeout=max(0.001, end - time.monotonic()),
            )
        except (asyncio.TimeoutError, TimeoutError):
            return self._write_result(0, total, "timed out waiting for an in-flight write")
        try:
            return await self._drain_async(data, end, budget)
        finally:
            self._write_lock.release()

    async def _write_chunk_async(self, fd, view: memoryview, sent: int,
                                 timeout: float) -> int:
        """Run a potentially blocking native write off the event loop."""
        if not self._pty.blocking_write:
            return self._write_chunk(fd, view, sent)
        worker = asyncio.create_task(
            asyncio.to_thread(self._write_chunk, fd, view, sent)
        )
        try:
            # Shield the worker: wait_for must not abandon a synchronous
            # WriteFile while write_async releases _write_lock.  The timeout
            # path below cancels the OS operation and joins this task first.
            return await asyncio.wait_for(asyncio.shield(worker),
                                          timeout=max(0.001, timeout))
        except (asyncio.TimeoutError, TimeoutError):
            try:
                self._pty.cancel_write(fd)
            except (OSError, ValueError):
                pass
            try:
                outcome = await worker
            except Exception:
                outcome = -1
            if outcome > 0:
                # The native write won the race with cancellation.  Preserve
                # its accepted count so _drain_async accounts for those bytes
                # before reporting any remainder as dropped.
                return outcome
            self._last_write_error = TimeoutError("native PTY write timed out")
            return -1
        except asyncio.CancelledError:
            # A caller cancellation must obey the same ownership rule: the
            # worker is cancelled at the OS boundary and joined before the
            # caller can release the per-session write lock.
            try:
                self._pty.cancel_write(fd)
            except (OSError, ValueError):
                pass
            try:
                await asyncio.shield(worker)
            except Exception:
                pass
            raise

    async def _drain_async(self, data: bytes, end: float, budget: float) -> dict:
        total = len(data)
        view = memoryview(data)
        self._last_write_error = None
        sent = 0
        while sent < total:
            fd = self.master_fd
            if fd is None or self.exit_code is not None:
                return self._write_result(sent, total, "session died mid-write")
            remaining = end - time.monotonic()
            if remaining <= 0:
                return self._write_result(
                    sent, total, f"deadline exceeded after {budget:.1f}s (child not reading)")
            n = await self._write_chunk_async(fd, view, sent, remaining)
            if n > 0:
                sent += n
                self.last_activity = time.time()
                # Yield between chunks: a multi-KB send must not monopolise the loop.
                await asyncio.sleep(0)
                continue
            if n < 0:
                return self._write_result(sent, total, f"pty closed ({self._last_write_error})")
            remaining = end - time.monotonic()
            if remaining <= 0:
                return self._write_result(
                    sent, total, f"deadline exceeded after {budget:.1f}s (child not reading)")
            if not await self._await_writable(fd, min(_WRITE_POLL_SLICE, remaining)):
                # Timed out or the fd is unregisterable — loop re-checks the deadline
                # and the session's liveness, so we can't spin forever.
                continue
        return self._write_result(sent, total)

    async def _await_writable(self, fd: int, timeout: float) -> bool:
        """Wait (without blocking the loop) until `fd` accepts more bytes."""
        if not self._pty.asyncio_fd:
            # A non-fd backend's write primitive is already running in a worker
            # thread. There is no selector event to await; yield and re-check the
            # deadline/liveness instead of asking ProactorEventLoop.add_writer.
            await asyncio.sleep(min(0.01, timeout))
            return False
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()

        def _ready() -> None:
            if not fut.done():
                fut.set_result(True)

        try:
            loop.add_writer(fd, _ready)
        except (OSError, ValueError):
            # fd closed under us; let the caller re-check liveness.
            await asyncio.sleep(min(0.01, timeout))
            return False
        try:
            await asyncio.wait_for(fut, timeout)
            return True
        except (asyncio.TimeoutError, TimeoutError):
            return False
        finally:
            try:
                loop.remove_writer(fd)
            except (OSError, ValueError):
                pass

    def resize(self, cols: int, rows: int) -> None:
        self.cols, self.rows = cols, rows
        if self.master_fd is not None and self.exit_code is None:
            try:
                self._pty.set_winsize(self.master_fd, rows, cols)
            except OSError:
                pass

    def kill(self, sig: int | None = None) -> None:
        if self.pid is None or self.exit_code is not None:
            return
        try:
            self._pty.kill(self.pid, self._pty.default_kill_signal if sig is None else sig)
        except ProcessLookupError:
            pass

    def reap(self) -> bool:
        """Non-blocking waitpid. Returns True if the child has exited (sets exit_code)."""
        if self.pid is None or self.exit_code is not None:
            return self.exit_code is not None
        try:
            outcome = self._pty.waitpid(self.pid)
        except ChildProcessError:
            self.exit_code = -1
            return True
        if outcome is NOT_EXITED:
            return False
        self.exit_code = outcome
        # Close the master now that the child is gone — the registration must come
        # off BEFORE the fd closes, from WHICHEVER thread reap() runs on (2026-06-11
        # incident; see attach_reader). Two hazards the first hotfix left open:
        #   * DELETE ?force=1 reaps in an EXECUTOR thread (asyncio.to_thread ->
        #     manager.remove): get_running_loop() raises there, so the deregister
        #     silently no-opped and everything leaned on the _on_readable self-heal.
        #   * a closed-but-still-registered fd NUMBER can be reused by a concurrently
        #     spawned session's master; a late remove_reader(number) then deregisters
        #     the NEW session's reader -> silently dead pane. Never close before
        #     deregistering: off-loop, hand BOTH steps to the loop thread, in order.
        if self.master_fd is not None:
            fd, self.master_fd = self.master_fd, None
            loop = getattr(self, "_loop", None)
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if (self._reader_added and loop is not None
                    and running is not loop and not loop.is_closed()):
                self._reader_added = False

                def _cleanup(fd=fd, loop=loop, backend=self._pty):
                    if backend.asyncio_fd:
                        try:
                            loop.remove_reader(fd)
                        except Exception:
                            pass
                    else:
                        backend.stop_reader(fd)
                    try:
                        backend.close(fd)
                    except OSError:
                        pass
                try:
                    loop.call_soon_threadsafe(_cleanup)
                    return True            # fd ownership handed to the loop thread
                except RuntimeError:       # loop shutting down — clean up here
                    pass
            if self._reader_added:
                if self._pty.asyncio_fd:
                    try:
                        (running or loop).remove_reader(fd)
                    except Exception:
                        pass
                else:
                    self._pty.stop_reader(fd)
                self._reader_added = False
            try:
                self._pty.close(fd)
            except OSError:
                pass
        return True

    @property
    def alive(self) -> bool:
        return self.exit_code is None

    def info(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "argv": self.argv,
            "cwd": self.cwd,
            "cols": self.cols,
            "rows": self.rows,
            "pid": self.pid,
            "alive": self.alive,
            "exit_code": self.exit_code,
            "created_at": self.created_at,
            "last_activity": self.last_activity,
            "close_requested_at": self.close_requested_at,
            "ring_bytes": len(self._ring),
            "subscribers": len(self._subscribers),
            # B2: agent identity + transcript hints for the observatory.
            "agent_kind": self.agent_kind,
            "transcript_path": self.transcript_path,
            "env": {k: self.env[k] for k in _INFO_ENV_KEYS if k in self.env},
        }
