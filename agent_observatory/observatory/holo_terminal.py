"""PTY adapter (ptyd-backed) + per-pane state heuristic.

STRICTLY READ-ONLY. This module reads agent terminals from the **ptyd** daemon over
loopback HTTP (observatory/ptyd_client.py) — NO subprocess, NO file writes.
It keeps its historical public surface so the rest of the observatory (app.py,
snapshot.py, PaneState, parse_prompt) is unchanged: a ptyd "session" is presented as
a "pane" (pane_id = ptyd session id, addr = the same stable id). Every helper degrades
to ''/[]/None when ptyd is unreachable or a session is gone — one bad session never
crashes the board.

Layering: only list_panes/list_panes_rich/capture/pane_pid/pane_in_mode were swapped to
ptyd. The higher-level helpers below them — is_prompt / parse_prompt (pure text),
PaneState (fed by capture) — work verbatim over the ptyd-backed primitives.

  D5  per-poll tail-hash: `/esc to interrupt/i` -> PROCESSING; else tail unchanged for
      >= IDLE_MS -> IDLE, otherwise WAITING.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import itertools
import os
import re
import threading
import time
import weakref
from typing import Optional

from . import config
from . import pane_composer
from . import terminal_protocol
from . import ptyd_client
from . import wavefront_session

# --- strip-capture TTL memo --------------------------------------------------
# ptyd renders `render=strip` by ANSI-stripping the WHOLE ring (up to 2MB). Its own
# render cache is keyed by the output sequence, so with N live agents (rings mutating
# every tick) it misses on essentially every call. One board rebuild fans a strip out
# several times PER pane (the History-view fallback + transcript.resolve), and active
# crews trigger rebuilds every couple seconds — so the same multi-MB ring gets stripped
# dozens of times a second, pinning BOTH ptyd and obs.
#
# The strip is history/marker text — a second of staleness is irrelevant to every caller
# (resolve markers don't move; the History-view fallback is rolling). So memo it per
# session for a short TTL: the many strips-per-rebuild collapse to one ptyd read per pane
# per window. The visible-screen render (render=screen, used for live idle detection) is
# deliberately NOT cached — turn/idle sensing must stay fresh.
_STRIP_TTL_S = float(os.environ.get("OBS_STRIP_CACHE_TTL_S", "2.0"))

# ------------------------------------------------- SHARED CAPTURES WITHIN ONE BACKGROUND TICK
# (capacity card 2, train run 2026-11-21_0001) The poller's history pass, the archive sweep and the
# Hermes tag sweep each captured the same panes on their own: the full stripped ring (up to 2 MB of
# JSON per pane) once for the recorder, again for the archive parser, again for the code/tool
# extractors, plus the visible screen. One cache now holds the last REAL ptyd read of each
# (pane, render): ``(activity key or None, text, fetch start, monotonic)``.
#
# Outside a tick (every request route, every gate, status sensing) ``capture`` behaves exactly as
# before: a strip may come from a read at most ``_STRIP_TTL_S`` old (the historical strip memo, now
# kept in this cache), and a screen is ALWAYS read fresh.
#
# Inside ``capture_tick(panes, listed_at)`` — one background pass, after it listed the panes — a
# cached read is reused only when it provably shows the ring at least as new as that list:
#   * it was fetched AFTER the pass listed the panes (it is what a fresh read now would show, or
#     newer), or
#   * it was fetched by a tick that saw the SAME activity key (ptyd's last_activity, cols, rows),
#     which moves on every byte in or out of the PTY and on every resize: an unchanged key means the
#     ring, and every rendering of it, is byte-identical.
# Anything else is read fresh from ptyd (never the time-based memo, which could predate the list),
# and that read is filed under the tick's key for the next consumer. So a tick never sees OLDER
# text than it would have read itself; sharing only removes duplicate reads.
_caps: dict = {}          # (sid, render) -> (activity key or None, text, fetched_at monotonic)
_caps_lock = threading.Lock()
_CAPS_MAX = 512
_TICK = threading.local()


@contextlib.contextmanager
def capture_tick(panes, listed_at: float):
    """Share captures across background consumers for this thread's pass (see above).

    ``panes``: the pass's own ``list_panes_rich()`` rows; ``listed_at``: ``time.monotonic()``
    taken right after that list answered (any time BEFORE it is also safe, just less sharing)."""
    acts = {}
    for p in panes or ():
        if isinstance(p, dict) and p.get("pane_id") and p.get("last_activity") is not None:
            acts[str(p["pane_id"])] = (p.get("last_activity"), p.get("pane_width"),
                                       p.get("pane_height"))
    outer = getattr(_TICK, "state", None)
    _TICK.state = {"acts": acts, "listed_at": float(listed_at)}
    try:
        yield
    finally:
        _TICK.state = outer


def prune_captures(live_ids) -> None:
    """Drop cached reads of panes that are gone, and reads older than any reuse rule can want."""
    live = {str(i) for i in (live_ids or ())}
    horizon = time.monotonic() - max(30.0, _STRIP_TTL_S)
    with _caps_lock:
        for key in [k for k, v in _caps.items() if k[0] not in live or v[2] < horizon]:
            _caps.pop(key, None)
            _caps_seq.pop(key, None)


def _store_capture(key, act, text: str, fetched_at: float, seq=None) -> None:
    with _caps_lock:
        _caps[key] = (act, text, fetched_at)
        _caps_seq[key] = seq
        if len(_caps) > _CAPS_MAX:   # bound: evict the oldest reads
            for k, _v in sorted(_caps.items(), key=lambda kv: kv[1][2])[:len(_caps) - _CAPS_MAX]:
                _caps.pop(k, None)
                _caps_seq.pop(k, None)


# ---------------------------------------------------------------- STRIP READ ORDER (reworks #7/#8)
# The recorder appends what a frame shows beyond the frame before it, so a closing pane's frames
# must reach it in the order ptyd SERVED them; request start times do not give that order (two
# requests can arrive at ptyd in either order). ptyd's answer carries no output position, so the
# readers that FEED the recorder — the background passes inside ``ordered_strip_reads()`` and the
# close's own read — serialize their strip reads of each pane (one in flight, under that pane's
# read lock) and number each successful read from one process-wide counter while still holding
# the lock. Per pane those numbers follow ptyd's serve order exactly. A cached read keeps its
# number.
#   * Page routes and every other reader are NOT ordered: no lock, no number, never delayed
#     (audit rework #8 — a route must never wait on, or be emptied by, another read).
#   * An ordered reader that cannot get the pane's lock within ``_READ_WAIT_S``:
#       - with ``fallback=True`` (the archive sweep, which only parses chat) does an ordinary
#         unordered read instead — real text with no number;
#       - with ``fallback=False`` (the history pass, the recorder's feeder) keeps waiting while
#         ``keep_waiting()`` says so (the pane is being closed: up to one full ptyd read), else
#         reads NOTHING and reports busy (``last_capture_busy``) — never "" as a frame, never an
#         unnumbered frame it could not place (audit reworks #8/#9).
#   * Inside ``ordered_strip_reads()`` only NUMBERED cached reads are reused.
#   * Screen reads are never ordered.
_READ_SEQ = itertools.count(1)
_READ_LOCKS: "weakref.WeakValueDictionary[str, threading.Lock]" = weakref.WeakValueDictionary()
_READ_LOCKS_GUARD = threading.Lock()
_caps_seq: dict = {}      # (sid, render) -> read number of the cached strip text (None: screen)
#: How long a strip read waits for another read of the same pane before calling the pane
#: unreadable for now ("" — exactly like a failed read). A ptyd answer takes milliseconds.
_READ_WAIT_S = 1.0


def _read_lock(sid: str) -> threading.Lock:
    with _READ_LOCKS_GUARD:
        lock = _READ_LOCKS.get(sid)
        if lock is None:
            lock = threading.Lock()
            _READ_LOCKS[sid] = lock
        return lock


def next_read_seq() -> int:
    """A new read number, later than every number handed out so far (for a stand-in reader)."""
    return next(_READ_SEQ)


_ORDERED = threading.local()


@contextlib.contextmanager
def ordered_strip_reads(*, fallback: bool = True, keep_waiting=None):
    """Make this thread's ``capture()`` strip reads ordered (see STRIP READ ORDER).

    ``fallback`` — when the pane's lock stays taken for ``_READ_WAIT_S``: True reads unordered
    instead; False reads nothing and reports busy (``last_capture_busy()``).
    ``keep_waiting`` — called (no arguments) when that first wait expires; True extends the wait to
    one full ptyd read. Decided THEN, not before the read: the history pass passes "the pane is
    being closed now" (audit rework #9 — a close can claim the pane during the wait)."""
    prev = (getattr(_ORDERED, "on", False), getattr(_ORDERED, "fallback", True),
            getattr(_ORDERED, "keep_waiting", None))
    _ORDERED.on, _ORDERED.fallback, _ORDERED.keep_waiting = True, fallback, keep_waiting
    try:
        yield
    finally:
        _ORDERED.on, _ORDERED.fallback, _ORDERED.keep_waiting = prev


def _strip_read(sid: str, wait_s: float, keep_waiting=None):
    """``(text, read number, busy)`` of one ptyd strip read serialized with this pane's other
    ordered reads. ``busy`` is True (and nothing was read) when the pane's lock stayed taken for
    ``wait_s`` — or, if ``keep_waiting()`` is true when that expires, for one full ptyd read in
    all. A failed read is ``("", None, False)``."""
    lock = _read_lock(sid)
    got = lock.acquire(timeout=wait_s)
    if not got and keep_waiting is not None:
        try:
            more = bool(keep_waiting())
        except Exception:  # noqa: BLE001 — an unknown answer: do not wait longer
            more = False
        if more:
            got = lock.acquire(timeout=max(0.0, _PTYD_TIMEOUT_S + 1.0 - wait_s))
    if not got:
        return "", None, True
    try:
        out = ptyd_client.snapshot(sid, timeout=_PTYD_TIMEOUT_S, render="strip")
        return (out, next(_READ_SEQ), False) if out else ("", None, False)
    finally:
        lock.release()


#: The read number (see STRIP READ ORDER) of the strip text the last ``capture()`` on this thread
#: returned — a cached read's own number on a hit; None for an unordered, screen or failed read.
_STAMP = threading.local()
#: What ``last_capture_seq()`` answers after ``reset_capture_seq()`` until a real ``capture()``
#: runs on this thread (so a caller can tell a stand-in reader from an unordered read).
NO_STAMP = object()


def reset_capture_seq() -> None:
    _STAMP.seq = NO_STAMP
    _STAMP.busy = False


def last_capture_busy() -> bool:
    """True when the last ``capture()`` on THIS thread read nothing because the pane's read lock
    stayed taken (an ordered read with ``fallback=False``)."""
    return bool(getattr(_STAMP, "busy", False))


def last_capture_seq():
    """The read number of the strip text the last ``capture()`` on THIS thread returned: None for
    an unordered/screen/failed read, ``NO_STAMP`` if none ran since ``reset_capture_seq()``."""
    return getattr(_STAMP, "seq", None)


def _capture_text(sid: str, render: str) -> str:
    """The rendered text of ``sid``: a cached read where the rules above allow it, else ptyd."""
    key = (sid, render)
    tick = getattr(_TICK, "state", None)
    act = tick["acts"].get(sid) if tick is not None else None
    now_m = time.monotonic()
    _STAMP.seq = None
    _STAMP.busy = False
    ordered = render == "strip" and getattr(_ORDERED, "on", False)
    with _caps_lock:
        hit = _caps.get(key)
        hit_seq = _caps_seq.get(key)
    if hit is not None and ordered and hit_seq is None:
        hit = None                                # an ordered reader reuses numbered reads only
    if hit is not None:
        h_act, h_text, h_at = hit
        if tick is not None:
            if h_at >= tick["listed_at"] or (act is not None and h_act == act):
                _STAMP.seq = hit_seq
                return h_text
        elif render == "strip" and _STRIP_TTL_S > 0 and now_m - h_at < _STRIP_TTL_S:
            _STAMP.seq = hit_seq
            return h_text                         # the historical strip memo
    out, seq = "", None
    busy = False
    fallback = getattr(_ORDERED, "fallback", True)
    if ordered:
        out, seq, busy = _strip_read(sid, _READ_WAIT_S, getattr(_ORDERED, "keep_waiting", None))
    if busy and not fallback:
        _STAMP.busy = True
        return ""                                 # read nothing; the caller keeps the pane as is
    if not ordered or busy:
        out = ptyd_client.snapshot(sid, timeout=_PTYD_TIMEOUT_S, render=render)
    if out:
        _store_capture(key, act, out, now_m, seq)  # stamped with the request's START
        _STAMP.seq = seq
    return out


# ---------------------------------------------------------------- ONE SESSION LIST PER BUILD
# (capacity card 2026-11-20_0001) A pass over every pane — the /api/terminals build, the poller's
# pane-state pass — used to download ptyd's WHOLE session list again for each pane, twice or more
# (``_processing_re_for``, ``_state_capture_lines``, ``_status_busy_for`` each look one row up), on
# top of the list the pass itself enumerated. With N panes that is O(N^2) JSON per pass.
#
# Inside ``session_scope()`` the first ``list_sessions`` answer is reused for the rest of the scope,
# on THIS thread only, and the per-pane helpers find their row in a pane-id map built once from
# it. Those helpers read a session's label, argv and agent kind, which are fixed for the
# session's life, so the answer they reach is the one a fresh list gives. Outside
# a scope — every destructive gate, every send, every other caller — nothing changes: each lookup
# is a fresh ptyd read, exactly as before.
_SCOPE = threading.local()


@contextlib.contextmanager
def session_scope():
    """Reuse one ptyd session list for every lookup made on this thread inside the block."""
    outer = getattr(_SCOPE, "state", None)
    if outer is not None:            # nested: the outer scope's list already serves this block
        yield
        return
    _SCOPE.state = {"sessions": None, "by_id": None}
    try:
        yield
    finally:
        _SCOPE.state = None


def _scoped_sessions():
    """``ptyd_client.list_sessions()`` — fetched once per active scope, fresh outside one."""
    state = getattr(_SCOPE, "state", None)
    if state is None:
        return ptyd_client.list_sessions()
    if state["sessions"] is None:
        state["sessions"] = ptyd_client.list_sessions()
    return state["sessions"]


def _session_row(target):
    """ptyd's session row for ``target`` (first match by id, as the old scans took), or ``None``.

    Inside a scope this is one dict lookup in a pane-id map built once from the scope's list;
    outside one it is a fresh list read and scan, exactly as before."""
    sid = str(target)
    state = getattr(_SCOPE, "state", None)
    if state is None:
        for s in ptyd_client.list_sessions():
            if str(s.get("id") or "") == sid:
                return s
        return None
    by_id = state.get("by_id")
    if by_id is None:
        by_id = {}
        for s in _scoped_sessions():
            by_id.setdefault(str(s.get("id") or ""), s)
        state["by_id"] = by_id
    return by_id.get(sid)


#: The colour path renders the raw ring through pyte (pure Python) on THIS side. Feeding a whole
#: 2MB ring costs ~2s per view; a bounded tail reconstructs the SAME visible screen (older bytes
#: scroll off the fixed grid) at ~7-13x the speed — byte-identical on screen. Matches the shape
#: path's own bounded-tail convention (the /live_pty perf lag fix). Env-tunable for a taller pane.
_ATTRS_TAIL_BYTES = int(os.environ.get("OBS_ATTRS_TAIL_BYTES", str(256 * 1024)))

# Octogent's exact PROCESSING heuristic: the Claude/Codex TUI prints an
# "esc to interrupt" affordance while a turn is actively running.
# RUNTIME-AWARE (added for opencode 1.16.2): claude/codex print "esc to interrupt"
# (with "to"); opencode prints "esc interrupt" (no "to") in the bottom-left while a
# turn is running. The opencode variant also has a `esc` keybinding hint in some
# footers, so we exclude "esc" preceded by a key-combo separator (`:`, `+`, `,`,
# or whitespace inside a keybinding context like `ctrl+esc` / `tab+esc`).
# CAVEAT (the codex "working out of the blue" false positive): claude/codex ALSO reuse the SAME
# "esc to interrupt" token in their MCP-server STARTUP banner —
#   "Starting MCP servers (0/2): codex_apps, example-mcp-vault (0s • esc to interrupt)"
# so a freshly-spawned pane that never ran a turn read PROCESSING -> working -> finished purely from
# booting MCP. Exclude any line that ALSO contains "Starting MCP servers"; a live turn's affordance
# is on its own footer line and still matches (line-anchored MULTILINE negative lookahead).
_ESC_INTERRUPT_NOT_MCP = re.compile(r"^(?!.*Starting MCP servers).*esc to interrupt",
                                    re.IGNORECASE | re.MULTILINE)
_ANTIGRAVITY_BUSY_LINE_PATTERN = (
    r"^\s*(?:[⠀-⣿]|[●⏺○•◍▸])?\s*(?:Running|Generating|Working)\b\.{0,3}\s*$"
)
_ANTIGRAVITY_HISTORY_BUSY_RE = re.compile(
    r"esc to cancel|" + _ANTIGRAVITY_BUSY_LINE_PATTERN,
    re.IGNORECASE | re.MULTILINE,
)
_PROCESSING_PATTERNS = {
    "claude":   _ESC_INTERRUPT_NOT_MCP,
    "codex":    _ESC_INTERRUPT_NOT_MCP,
    "opencode": re.compile(r"(?<![+\w:,])esc interrupt", re.IGNORECASE),
    # Qwen Code v0.18.3 renders this exact affordance only while a turn is active.
    "qwen":     re.compile(r"esc to cancel", re.IGNORECASE),
    # Antigravity's rendered screen can retain either the busy-only footer OR its spinner-led
    # status row. Kitty keyboard-protocol repaint residue can displace the footer while the
    # Generating row remains clean, so either live shape proves the pane is processing.
    "antigravity": re.compile(
        r"esc to cancel|" + _ANTIGRAVITY_BUSY_LINE_PATTERN,
        re.IGNORECASE | re.MULTILINE),
    # Hermes shows an input-box hint "msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel"
    # for the ENTIRE duration of a turn, and a bare "❯ " when idle (empirically 45/45 busy
    # ticks present, absent at idle). "Ctrl+C cancel" is the most distinctive busy token.
    "hermes":   re.compile(r"Ctrl\+C cancel", re.IGNORECASE),
    # Kimi Code (Moonshot) renders a braille spinner + "Composing... Ns · N tokens" ONLY while a turn
    # is streaming; idle shows the "── input ──" box (no "Composing"). Without this kimi fell back to
    # claude's "esc to interrupt" (which it never prints) so a working pane read as WAITING/IDLE.
    "kimi":     re.compile(r"Composing\.\.\.", re.IGNORECASE),
    # grok (xAI Build CLI) bottom bar GAINS "Ctrl+c:cancel │ Ctrl+Enter:interject" while a turn runs;
    # idle shows only "Shift+Tab:mode │ Ctrl+.:shortcuts". "Ctrl+c:cancel" is the busy-only token.
    "grok":     re.compile(r"Ctrl\+c:cancel", re.IGNORECASE),
}
_PROCESSING_RE = _PROCESSING_PATTERNS["claude"]   # default for unknown runtimes

# The robot lanes whose human input contract is backed by ptyd's committed ledger.  Status
# entry must not wait for their provider transcript binding: that binding can materialise a poll
# later, while the ledger event exists at the instant the terminal's Enter reaches the child.
# wavefront joined 2026-10-26: without it a turn typed in its terminal never left idle.
_STATUS_LEDGER_KINDS = frozenset(
    ("claude", "codex", "kimi", "qwen", "grok", "opencode", "hermes", "antigravity",
     "wavefront")
)


def _antigravity_busy_history_token(text: str) -> tuple[int, int]:
    """Monotonic-ish identity of busy-only markers in Antigravity's stripped PTY ring.

    The normal 10-second state cadence can miss a complete short turn: Antigravity draws its
    ``Generating``/``esc to cancel`` frame for a few seconds, then replaces it with the idle
    composer before the next rendered-screen sample.  The raw ring retains those repaint bytes.
    Count plus final offset detects a newly crossed busy frame while the ring grows, and still
    detects a new tail marker when an old one rolls out of the bounded ring at equal count.
    """
    count, last = 0, -1
    for match in _ANTIGRAVITY_HISTORY_BUSY_RE.finditer(str(text or "")):
        count += 1
        last = match.start()
    return count, last


def _antigravity_busy_history_advanced(
        previous: tuple[int, int], current: tuple[int, int]) -> bool:
    """True only when ``current`` proves a busy marker newer than ``previous``."""
    return current[0] > previous[0] or current[1] > previous[1]


def _committed_status_input_observation(target) -> dict | None:
    """Read clean committed human input identities directly from this pane's ptyd ledger.

    This is deliberately a status-owned read, independent of provider binding.  A draft,
    control/menu key, machine write, or bare Enter has no clean non-empty ledger event and is
    therefore invisible here.  ``seq`` is the only identity: prompt text and timestamps never
    decide whether an event was already stamped.

    INCREMENTAL (capacity card 2026-11-20_0001): every call is a real ledger read, but after the
    first one it asks only for the events after the last ``seq`` it saw (``after=<cursor>``)
    instead of the whole ledger each time — see ``_LEDGER_CURSORS`` for why the answer is exactly
    the one a full read gives, and why no read is ever skipped.
    """
    key = str(target)
    with _LEDGER_LOCK:
        held = _LEDGER_CURSORS.get(key)
    if held is not None:
        try:
            ledger = ptyd_client.input_log(key, after=held["cursor"])
        except Exception:  # noqa: BLE001 — input is additive; screen sensing remains available
            return None
        if not isinstance(ledger, dict):
            return None
        if ledger.get("session_started_at") != held["started"] \
                or not _is_int(ledger.get("seq")) or ledger["seq"] < held["cursor"] \
                or not _is_int(ledger.get("first_seq")):
            held = None              # not the ledger the cursor belongs to: read it whole
    if held is None:
        try:
            ledger = ptyd_client.input_log(key, after=0)
        except Exception:  # noqa: BLE001 — input is additive; screen sensing remains available
            return None
        if not isinstance(ledger, dict):
            return None
        latest = latest_direct = None
    else:
        latest, latest_direct = held["latest"], held["latest_direct"]
    for event in ledger.get("events") or ():
        if not isinstance(event, dict) or event.get("mixed"):
            continue
        seq = event.get("seq")
        source = str(event.get("source") or "")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1 \
                or source not in ("observatory_sendbox", "direct_terminal") \
                or not str(event.get("text") or "").strip():
            continue
        clean = {"input_seq": seq, "input_source": source, "at": event.get("at")}
        if latest is None or seq > latest["input_seq"]:
            latest = clean
        if source == "direct_terminal" and (
                latest_direct is None or seq > latest_direct["input_seq"]):
            latest_direct = clean
    # Retention drops the OLDEST events first. A remembered maximum below the oldest retained seq
    # is gone from a full read too — and so is every smaller event of its kind — so a full read
    # would answer "none" for it: answer the same.
    first_seq = ledger.get("first_seq")
    if _is_int(first_seq):
        if latest is not None and (first_seq == 0 or latest["input_seq"] < first_seq):
            latest = None
        if latest_direct is not None and (first_seq == 0
                                          or latest_direct["input_seq"] < first_seq):
            latest_direct = None
    if _is_int(ledger.get("seq")) and _is_int(first_seq) \
            and ledger.get("session_started_at") not in (None, ""):
        with _LEDGER_LOCK:
            prev = _LEDGER_CURSORS.get(key)
            if prev is None or prev["started"] != ledger["session_started_at"] \
                    or ledger["seq"] >= prev["cursor"]:
                if len(_LEDGER_CURSORS) >= _LEDGER_CURSORS_MAX and key not in _LEDGER_CURSORS:
                    _LEDGER_CURSORS.clear()
                _LEDGER_CURSORS[key] = {"cursor": ledger["seq"],
                                        "started": ledger["session_started_at"],
                                        "latest": latest, "latest_direct": latest_direct}
    if latest is None:
        return None
    return {"latest_input": dict(latest),
            "latest_direct_terminal": dict(latest_direct) if latest_direct else None}


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# The status lane's per-pane ledger cursor (capacity card 2026-11-20_0001). The read used to fetch
# the WHOLE ledger (``after=0``) for every agent pane on every /api/terminals call and every
# pane-state pass. The observation is two maxima over the retained clean events (newest input,
# newest direct-terminal input), so it can be kept and folded forward: a read with
# ``after=<cursor>`` adds only the new events. Equal to a full read because
#   * ptyd numbers events in commit order and ``after=`` returns every retained event above it;
#   * retention discards oldest first, so a kept maximum that falls below ``first_seq`` means no
#     event of its kind is retained any more (cleared above), exactly what a full read would show;
#   * a different ``session_started_at`` or a ``seq`` below the cursor is another ledger: the
#     cursor is dropped and the ledger read whole.
#
# NO READ IS SKIPPED, not even for a pane whose ``last_activity`` has not moved (rework #4). ptyd
# stamps ``last_activity`` on each accepted chunk of a write and commits the submitted line only
# when the whole write returns — which, for a child that stops reading, is the write deadline
# later (``PTYD_WRITE_DEADLINE``, default 10 s, ptyd's own setting). An old, unchanged stamp
# therefore does not prove a write has committed; the audit reproduced a real backpressured write
# committing its line 8+ s after its last stamp. Every observation reads, so that line shows on the
# very next pass. (Skipping safely needs a ptyd-side committed-seq signal in the session list.)
_LEDGER_CURSORS: dict = {}     # pane id -> {"cursor", "started", "latest", "latest_direct"}
_LEDGER_LOCK = threading.Lock()
_LEDGER_CURSORS_MAX = 1024


def _provider_turn_observation(target) -> dict | None:
    """Read the provider lane's plain completion fact.

    Dependency direction is one-way: the provider coordinator publishes into its own registry
    and never imports this status module.  Input entry is intentionally not joined here: the
    status-owned ledger reader above must run before a provider record exists, while this fact
    continues to own only the positive end-of-turn signal.
    """
    try:
        from chat_history import provider_session_registry

        record = provider_session_registry.lookup(str(target))
        if not isinstance(record, dict) or record.get("effective_source") != "provider" \
                or record.get("retired_at"):
            return None
        fact = record.get("last_provider_turn_recorded")
        if not isinstance(fact, dict):
            fact = None
        return {"recorded_turn": fact}
    except Exception:  # noqa: BLE001 — an additive status signal always fails back to screen
        return None

# WORK ACTIVITY: a per-runtime signal that the agent is ACTIVELY running tools, used to flip a
# prompted pane thinking->working the INSTANT a tool runs (before the grace fallback). Newer claude
# never prints individual ⏺ Read()/Bash() lines — it collapses tools into a PRESENT-TENSE progress
# line, "● Reading 1 file, running 4 shell commands…", which switches to PAST tense ("Read 1 file,
# ran 4 shell commands", no …) when done. So present-continuous verb + count + tool-noun = working;
# the past-tense/completed form deliberately does NOT match (the turn is finishing). Anchored to the
# line start (optional bullet glyph) so ordinary reply prose mentioning a file count doesn't trip it.
_WORK_ACTIVITY_PATTERNS = {
    "claude": re.compile(
        r"^\s*(?:[●⏺○•◍]\s*)?(?:Reading|Writing|Editing|Searching|Updating|Creating|Listing|Fetching|Exploring)\s+\d+\s+(?:files?|items?|director(?:y|ies))\b"
        r"|^\s*(?:[●⏺○•◍]\s*)?(?:Running|Executing)\s+\d+\s+(?:shell\s+)?commands?\b",
        re.IGNORECASE | re.MULTILINE),
}

# BUFFERED-OUTPUT runtimes emit NOTHING to the screen during a turn (issue #1 — wavefront): the reply is
# produced by a BLOCKING call (holo_army/wavefront/loop/controller.py:169 `s.client.complete`) and
# printed all at once only when done (:178), and the wavefront TUI (tui/render.py) renders NO
# interrupt/cancel footer. So for the entire (often >20 s) generation the screen is byte-identical to
# idle: there is no busy token a PROCESSING regex could match, AND the normal "stable for WORK_SETTLE_S
# -> idle" settle would falsely flip a still-working pane to idle mid-turn. For these runtimes a
# PROMPTED pane HOLDS on thinking until a turn-DONE marker appears or THINKING_TIMEOUT_S elapses,
# rather than settling on screen-stability alone.
_BUFFERED_OUTPUT_RUNTIMES = frozenset({"wavefront"})
# wavefront turn-DONE markers (holo_army/wavefront/tui/render.py): the "✓ done" finish line, or the
# branded "◆ <model> ›" prompt REPRINTED (bare, no goal after it) once the turn ends (__main__.py:120).
# Both mean the pane has stopped generating. The prompt is line-anchored and must END at "›" — a
# mid-turn line echoes the goal after the glyph ("◆ gemma › build a …") and so must NOT match. The
# startup "Ready — type what you want" hint is deliberately NOT a done marker: it can linger in the
# tail during the first turn and would false-settle a working pane.
_BUFFERED_DONE_PATTERNS = {
    "wavefront": re.compile(
        r"✓\s*done|^\s*◆[^\n›]*›\s*$",
        re.IGNORECASE | re.MULTILINE),
}


# ---------------------------------------------------------------- CLI-STATUS LIVENESS
# THE THIRD LIVENESS SIGNAL (card §9). The engines already have two: the pane TAIL FINGERPRINT
# and the pane's PROCESS TREE. Both are blind to the same two cases, and both cost a real crew:
#
#   1. Pure API-side THINKING. The model is reasoning server-side — zero local CPU, and the screen
#      is frozen except for one counter (the codex >25 min thinking pause). Tail: unchanged.
#      Process tree: idle. Both say "dead"; the agent is working.
#   2. Work in DETACHED CHILDREN. The tool the agent launched is not a descendant of the pane's
#      shell, so the process-tree sampler never sees it (the TTS-2 auditor case).
#
# But every one of these CLIs SELF-REPORTS that it is working, in its own status line. Parsing that
# line is the signal the other two cannot fake. Two classes, because the CLIs differ:
#
#   MOVEMENT  — the line carries a counter that CLIMBS (claude's elapsed + token count, codex's
#               seconds, grok's seconds). Liveness = the captured value CHANGED between polls. A
#               frozen counter is NOT alive, so a hung render can never hold a turn open forever.
#   PRESENCE  — the line carries no counter at all (opencode's bare `Thinking`, antigravity's
#               `Generating`/`Working`). Liveness = the line is ON SCREEN. Their animated spinner
#               glyph is what already feeds the tail-hash guard, so presence adds the API-thinking
#               case without weakening anything.
#
# PER-CLI STRUCTURE, never one over-broad regex across CLIs (the repo rule, and the
# antigravity transcript-leak lesson): each pattern is anchored to that CLI's own line shape, and
# each ships with an anti-overreach test proving ordinary reply prose does NOT match. A CLI with no
# such line simply has no entry here and keeps today's signals unchanged.
_STATUS_MOVING = "moving"
_STATUS_PRESENT = "present"

_STATUS_BUSY_PATTERNS = {
    # claude: "✻ Catapulting… (19s · ↓ 1.1k tokens)" / "Mulling… (4s · thought for 2s)".
    # STRUCTURE, NOT VERB. The spinner verb is drawn from a large rotating pool (Mulling,
    # Catapulting, Reticulating, Puzzling, …) and claude adds new ones freely, so the verb is
    # matched by SHAPE — any word wearing an ellipsis — and never enumerated.
    # THE ELAPSED TIMER IS THE COUNTER. It is the one segment ALWAYS present the moment the meter
    # is drawn; the "↓ N tokens" segment is not (it is absent early in a turn, and the arrow glyph
    # varies), so keying on it made a working pane report NOTHING for the first seconds of every
    # turn — the engine then read the pane as settled-idle and typed over live work. Group b keeps
    # the token counter when it IS there (a second independent movement source), but group a alone
    # is enough: seconds shown and climbing = working, meter gone = the turn is done.
    # Line-anchored with an optional spinner glyph, so a reply sentence that merely quotes a
    # duration ("it took (4s) to run") can never be mistaken for the status line.
    "claude": (_STATUS_MOVING, re.compile(
        r"^[^\S\n]*(?:[✻⊛✱✽✢*●⏺○•◍][^\S\n]*)?[A-Za-z][A-Za-z-]{2,}(?:…|\.\.\.)[^\S\n]*"
        r"\([^\S\n]*(?P<a>(?:\d+h[^\S\n]*)?(?:\d+m[^\S\n]*)?\d+s)\b"
        r"(?:[^)\n]*?[↓↑⚒][^\S\n]*(?P<b>[\d.]+[km]?)[^\S\n]*tokens?\b)?",
        re.IGNORECASE | re.MULTILINE)),
    # codex: "• Working (23s • esc to interrupt)" — the seconds tick. Anchored on the parenthesised
    # seconds immediately after the Working keyword, so a reply sentence using the word survives.
    "codex": (_STATUS_MOVING, re.compile(
        r"\bWorking\s*\(\s*(?P<a>\d+(?:\.\d+)?)\s*s\b", re.IGNORECASE)),
    # grok: "Thinking… 12.4s" — seconds tick, same MOVEMENT class as codex (not presence-only).
    # The ellipsis + a numeric seconds token is the structure; bare "Thinking" prose does not match.
    "grok": (_STATUS_MOVING, re.compile(
        r"Thinking\s*(?:…|\.\.\.)\s*(?P<a>\d+(?:\.\d+)?)\s*s\b", re.IGNORECASE)),
    # opencode: a bare `Thinking` status line behind an animated braille spinner — PRESENCE-only,
    # there is no counter to watch. Anchored to the spinner-led status line (U+2800–U+28FF is
    # opencode's live working indicator, same glyph class opencode_screen._CHROME_SPINNER_RE uses),
    # so a chat message containing the word "thinking" is never mistaken for the status line.
    "opencode": (_STATUS_PRESENT, re.compile(
        r"^\s*[⠀-⣿]\s*Thinking\b", re.IGNORECASE | re.MULTILINE)),
    # antigravity: a bare `Running` / `Generating` / `Working` busy line — presence-only like
    # opencode.
    # Line-anchored (optional spinner glyph) so reply prose using either word survives; the
    # transcript parser's own _BUSY_WORDS list is the same knowledge, kept per-CLI.
    "antigravity": (_STATUS_PRESENT, re.compile(
        _ANTIGRAVITY_BUSY_LINE_PATTERN,
        re.IGNORECASE | re.MULTILINE)),
}


def _status_busy_for(target):
    """``(class, pattern)`` for `target`'s CLI, or ``None`` when that CLI has no status line.

    Resolves the runtime the SAME way :func:`_processing_re_for` does — off ptyd's session record
    (label, then argv basename) — and deliberately NOT off PaneState's ``kind`` kwarg: the crew and
    conveyor sensors call ``update(pane_id, now)`` with no kind at all, so a kind-keyed lookup would
    be inert for exactly the engines this signal exists to serve. Unknown runtime ⇒ ``None`` ⇒ no
    signal (today's behavior), never a wrong CLI's pattern."""
    try:
        s = _session_row(target)
        if s is not None:
            lab = (s.get("label") or "").strip().lower()
            if lab in _STATUS_BUSY_PATTERNS:
                return _STATUS_BUSY_PATTERNS[lab]
            argv = _session_argv(s)
            if argv:
                base = os.path.basename(argv[0]).lower()
                if base in _STATUS_BUSY_PATTERNS:
                    return _STATUS_BUSY_PATTERNS[base]
            runtime = _agent_kind_of(s)
            if runtime in _STATUS_BUSY_PATTERNS:
                return _STATUS_BUSY_PATTERNS[runtime]
    except Exception:  # noqa: BLE001 — a ptyd hiccup degrades to no signal, never kills a turn
        pass
    return None


def _state_capture_lines(target) -> Optional[int]:
    """Visible-row budget for turn sensing, widened only for OpenCode's centered canvas.

    OpenCode 1.18 renders its narrow TUI around the vertical midpoint of a 300-row product pane;
    the last 30 rows contain only cwd/version chrome.  Its spinner and ``esc interrupt`` marker are
    therefore present on the visible screen but absent from the historical tail window.  ``None``
    asks :func:`capture` for the complete visible screen.  Every other runtime keeps the existing
    ``PANE_VIEW_LINES`` budget byte-for-byte.

    WHICH runtimes need the widening is read from ``pane_composer.FLOATING_COMPOSER_KINDS`` rather
    than named here. That set is the same fact the DELIVERY paths ask for — the crew driver and the
    train conveyor read a composer through ``pane_composer.window_lines``/``region``, and
    ``observatory.actions``' submit verifier resolves its own read window through THIS function —
    so a runtime that starts or stops centring its canvas has exactly one place to be corrected. A
    second list is how the sensing half and the delivery half come to disagree about the same CLI.
    """
    try:
        sess = _session_row(target)
        if sess is not None:
            label = str(sess.get("label") or "").strip().lower()
            if (label in pane_composer.FLOATING_COMPOSER_KINDS
                    or _agent_kind_of(sess) in pane_composer.FLOATING_COMPOSER_KINDS):
                return None
    except Exception:  # noqa: BLE001 — lookup failure retains the bounded legacy capture
        pass
    return config.PANE_VIEW_LINES


def status_busy_token(target, text: Optional[str] = None) -> Optional[str]:
    """This pane's CLI-status busy token, or ``None`` if it is not self-reporting work.

    The token is what the CALLER compares across polls:

    * MOVEMENT CLIs → the captured counter value(s). A caller treats a CHANGED token as liveness;
      an unchanged one is NOT alive (a frozen counter must never hold a turn open).
    * PRESENCE CLIs → a constant marker. Its mere presence is the liveness signal, so a caller
      treats "token is not None" as alive.

    The class is encoded in the token's prefix (``moving:`` / ``present:``) so one string carries
    both facts and callers need no second lookup. ``None`` = no busy line on screen (idle, or a CLI
    with no such line) ⇒ the caller falls back to its existing signals, unchanged.

    Reads the pane's visible tail through the same seam PaneState uses; `text` overrides the
    capture (the test seam, and how a caller that already has the screen avoids a second read)."""
    spec = _status_busy_for(target)
    if spec is None:
        return None
    kind, pattern = spec
    if text is None:
        try:
            text = capture(target, lines=_state_capture_lines(target))
        except Exception:  # noqa: BLE001 — a capture hiccup degrades to no signal
            return None
    m = pattern.search(text or "")
    if m is None:
        return None
    if kind == _STATUS_PRESENT:
        return f"{_STATUS_PRESENT}:1"
    groups = [g for g in (m.groupdict().get("a"), m.groupdict().get("b")) if g]
    return f"{_STATUS_MOVING}:" + "|".join(groups)


def status_busy_is_presence(token: Optional[str]) -> bool:
    """True iff `token` came from a PRESENCE-class CLI (alive on presence, not on change)."""
    return bool(token) and token.startswith(f"{_STATUS_PRESENT}:")


def _processing_re_for(target) -> "re.Pattern[str]":
    """Per-runtime PROCESSING regex for `target` (a pane id / ptyd session).

    Looks up ptyd's session record for the pane and picks the matching pattern from
    `_PROCESSING_PATTERNS`. Falls back to the default (claude's "esc to interrupt") for
    any unknown runtime — the default is the safest because opencode's "(?<!...)esc
    interrupt" would NOT match a claude pane (different text), so the default can
    never spuriously miss an opencode pane, only over-detect a generic shell pane that
    happens to print "esc to interrupt" (a vanishingly rare case)."""
    try:
        s = _session_row(target)
        if s is not None:
            lab = (s.get("label") or "").strip().lower()
            if lab in _PROCESSING_PATTERNS:
                return _PROCESSING_PATTERNS[lab]
            # Fall through: try argv probe in case label is generic
            argv = _session_argv(s)
            if argv:
                base = os.path.basename(argv[0]).lower()
                if base in _PROCESSING_PATTERNS:
                    return _PROCESSING_PATTERNS[base]
            runtime = _agent_kind_of(s)
            if runtime in _PROCESSING_PATTERNS:
                return _PROCESSING_PATTERNS[runtime]
    except Exception:  # noqa: BLE001
        pass
    return _PROCESSING_RE

# ASKING: the agent has PAUSED and is waiting for the OPERATOR to answer a question /
# approve an action. Every interactive claude prompt (tool-permission, edit confirm,
# plan approval, AskUserQuestion) renders a numbered choice list with a `❯` selector
# cursor on an option; codex approvals and y/n prompts are covered too. This only ever
# shows when NOT processing (no "esc to interrupt"), so it slots between the two. Kept
# specific to avoid firing on ordinary numbered output (requires the selector glyph or
# an explicit prompt phrase).
#
# NEGATIVE examples (must NOT match):
#   * The crew engine's own re-prompt: "Append exactly one verdict now: `.../bin/<role>
#     verdict PASS|NEEDS_FIX|FAIL "reason"`" — contains `verdict PASS|NEEDS_FIX|FAIL`
#     which is meta-commentary, not an interactive prompt. We protect this with a
#     negative lookbehind on `verdict ` (the engine's prompt syntax).
#   * Codex's idle prompt bar "› Improve documentation in @filename" with a model tag
#     below it (e.g. "gpt-5.5 xhigh …") — that's codex IDLING between turns, not ASKING.
#     We require EITHER a numbered-choice selector (the strong signal) OR a confirmed
#     permission/approval phrase to fire, not just the bare `❯` prompt-bar.
#   * An agent's own REPLY that quotes a prompt token or question mid-sentence: a header
#     list like `"paid (yes/no)", "online (y/n)"`, or "the CLI asked: Do you want to
#     create x.py?". This tail is the whole visible screen, so the agent's last reply sits
#     in it above the idle composer. Matched anywhere, a finished claude coder read ASKING
#     for hours (run 2026-11-15_0003): "asking you" on the tile, and the train's autoclose
#     skipped the pane as busy every tick. So a y/n token counts only where a prompt puts
#     it — ending its line (a ':'/'?'/'>' or a box edge may follow) — and a dialog question
#     only where a dialog puts it — starting its line (after indent / a box edge / '?').
_ASKING_RE = re.compile(
    r"(?:^|\n)\s*(?:[│|]\s*)?[❯>]\s*\d+\.\s"                 # selector cursor on a numbered choice
    r"|(?<!verdict )enter to select"                          # the AskUserQuestion/menu footer (NOT engine re-prompt)
    r"|(?:tab/?)?arrow keys to navigate"                      # … (single- AND multi-select forms)
    r"|^[ \t]*(?:[│|?][ \t]*)?"                               # a dialog question STARTS its line
    r"(?:do you want to (?:proceed|make this edit|create|continue|run)"
    r"|would you like to (?:proceed|continue))"
    r"|(?:\(y/n\)|\[y/n\]|\(yes/no\))[ \t:?>│|]*$"            # a y/n token ENDS its line (any case)
    r"|allow this command|approve this (?:command|action)|waiting for (?:your )?(?:input|approval)",
    re.IGNORECASE | re.MULTILINE,
)

# A read should never hang the poller.
_PTYD_TIMEOUT_S = 5


def _command_of(sess: dict) -> str:
    """Display command for a session: argv[0] basename (claude/codex/bash/…).

    Unwrapped, because for a confined pane argv[0] is the sandbox and this field is provenance —
    see ``_session_argv``."""
    argv = _session_argv(sess)
    if argv:
        return os.path.basename(str(argv[0]))
    return sess.get("agent_kind") or ""


def _session_argv(sess: dict) -> list:
    """The session's argv with any sandbox wrapper removed — the program, not the wrapper.

    A PANE'S IDENTITY IS THE PROGRAM IT RUNS. Card item 8a's CONFINEMENT ERA spawned each
    journey CLI inside bwrap, and every per-CLI rule in this module matches on ``argv[0]``:
    unwrapped, a real claude pane classified as a generic shell, the ledger consumer saw zero
    eligible panes, and the chat lane silently lost every direct_terminal turn. The lane is
    DISCARDED now (operator correction 2026-08-11: direct PTY processes like V1), but recorded
    argv's from that era still exist in fixtures and session tables, so the unwrap stays —
    INLINED from the deleted chat_history/workspace.py: a bwrap argv from that lane ends its
    wrapper flags with ``--die-with-parent`` (the sentinel takes no argument, so the split
    point is unambiguous and no caller has to know bwrap's flag arities). An argv that is not
    that wrapper comes back untouched, so ordinary panes take the identical path they always
    did.
    """
    argv = [str(a) for a in (sess.get("argv") or [])]
    if not argv or os.path.basename(str(argv[0])) != "bwrap":
        return argv
    try:
        cut = len(argv) - 1 - argv[::-1].index("--die-with-parent")
    except ValueError:
        return argv                      # a bwrap invocation that is not ours: leave it alone
    inner = argv[cut + 1:]
    return inner or argv


def _agent_kind_of(sess: dict) -> str:
    """The pane's agent kind, with a distinct "wavefront" kind layered on additively.

    ptyd's own inference (session.py:_infer_agent_kind) only knows claude/codex/shell, so a
    Holo Army *wavefront* soldier reports as the generic "shell". Here — purely in the read/display
    layer, no ptyd change, no behavior change — we recognise wavefront from its OWN spawn signature
    (argv[0] == "wavefront", a "-m holo_army.wavefront" invocation, or the WAVEFRONT_MODEL env marker the wavefront spawner
    sets) and surface it as "wavefront" so the grid can give it its own glyph + gold accent. Falls
    back to whatever ptyd reported, so claude/codex/shell panes are untouched.
    """
    argv = _session_argv(sess)
    if argv:
        if os.path.basename(argv[0]).lower() == "wavefront":
            return "wavefront"
        # opencode reports as the generic "shell" from ptyd (_infer_agent_kind only knows
        # claude/codex); surface it as "opencode" so the roster classifies it as an AI pane
        # (is_ai via inject._AI_KINDS) and the grid picks its own glyph.
        if os.path.basename(argv[0]).lower() == "opencode":
            return "opencode"
        # Qwen Code is a Node CLI whose Linux process comm is currently "MainThread".
        # Its fixed spawn argv is authoritative and keeps it out of the generic shell bucket.
        if os.path.basename(argv[0]).lower() == "qwen":
            return "qwen"
        # Antigravity's executable is named `agy`; give it the product runtime identity.
        if os.path.basename(argv[0]).lower() == "agy":
            return "antigravity"
        # hermes also reports as the generic "shell" from ptyd; surface it as "hermes" so the
        # roster classifies it as an AI pane (inject._AI_KINDS) and turn-sensing picks its regex.
        if os.path.basename(argv[0]).lower() == "hermes":
            return "hermes"
        # xAI grok (Grok Build CLI) also reports as the generic "shell" from ptyd; surface it
        # as "grok" so the roster classifies it as an AI pane (inject._AI_KINDS) and the grid
        # gives it its own kind instead of a plain shell.
        if os.path.basename(argv[0]).lower() == "grok":
            return "grok"
        # Kimi Code CLI (uv-tool python script) reports as the generic "shell" from ptyd; surface it
        # as "kimi" so the archive sweep + roster treat it as an AI pane (else the sweep skips it and
        # the reply/tools/code are never stored — the agent_kind-detection trap from wavefront).
        if os.path.basename(argv[0]).lower() in ("kimi", "kimi-cli"):
            return "kimi"
        # `python -m holo_army.wavefront` style launch.
        if "-m" in argv:
            try:
                mod = argv[argv.index("-m") + 1]
            except IndexError:
                mod = ""
            if mod == "holo_army.wavefront" or mod.startswith("holo_army.wavefront"):
                return "wavefront"
    env = sess.get("env") or {}
    if isinstance(env, dict) and env.get("WAVEFRONT_MODEL"):
        return "wavefront"
    reported = sess.get("agent_kind") or ""
    # PTYD INFERS FROM argv[0] TOO, so a sandbox-wrapped pane reaches it as "shell" and the rules
    # above only cover the runtimes ptyd never knew. claude and codex it DOES know, which is
    # exactly why they were the two that broke: everything above passed them through to an answer
    # derived from the wrapper. Applied only to a GENERIC report, so nothing ptyd identified is
    # ever second-guessed here.
    if argv and reported in ("", "shell", "pty"):
        base = os.path.basename(argv[0]).lower()
        if base in ("claude", "codex"):
            return base
    return reported


# --- panes (ptyd sessions presented as panes) ------------------------------

def list_panes() -> list[dict]:
    """Every ptyd session with identity, command, liveness, and current PTY geometry.

    A ptyd session id is a stable UUID, so pane_id == addr == the id (no address churn).
    ``pane_width``/``pane_height`` are the daemon's live dimensions, not spawn constants;
    callers that temporarily resize can therefore restore exactly what a viewer left behind.
    Returns [] if ptyd is unreachable or has no sessions.
    """
    panes: list[dict] = []
    for s in ptyd_client.list_sessions():
        sid = s.get("id")
        if not sid:
            continue
        panes.append({"addr": sid, "pane_id": sid, "command": _command_of(s),
                      "alive": s.get("alive", True),
                      "pane_width": s.get("cols"), "pane_height": s.get("rows")})
    return panes


class _PaneRows(list):
    """List-compatible pane rows with positive-vs-failed enumeration provenance.

    ``closed_on_request`` passes ptyd's ``{session_id: requested_at}`` through: the panes a
    client ended through ptyd's DELETE, still known after their rows are gone."""

    def __init__(self, rows=(), *, enumeration_ok: bool = True,
                 closed_on_request: Optional[dict] = None):
        super().__init__(rows)
        self.enumeration_ok = bool(enumeration_ok)
        self.closed_on_request = dict(closed_on_request or {})


def list_panes_rich() -> list[dict]:
    """Every ptyd session with display metadata for the LIVE page (read-only).

    Every live agent session with display metadata. ptyd has no windows/layout, so
    `session`/`window_name`/`title` all carry the session label, `pane_index` is 0,
    and `active` is unused (False). `dead` = not alive (exited child still in table).
    [] if ptyd is down.
    """
    sessions = _scoped_sessions()
    panes: list[dict] = _PaneRows(
        enumeration_ok=getattr(sessions, "trusted", True),
        closed_on_request=getattr(sessions, "closed_on_request", None))
    for s in sessions:
        sid = s.get("id")
        if not sid:
            continue
        label = s.get("label") or _command_of(s) or sid
        panes.append({
            "addr": sid,
            "pane_id": sid,
            "command": _command_of(s),
            "session": label,
            "window_index": "0",
            "pane_index": "0",
            "window_name": label,
            "active": False,
            "dead": not s.get("alive", True),
            "title": label,
            "pane_width": s.get("cols"),
            "pane_height": s.get("rows"),
            # The SPAWN geometry, as a constant — NOT the live size above.
            #
            # pane_width/pane_height are whatever the PTY is RIGHT NOW, and a viewed tile
            # shrinks the real PTY to its own box (FitAddon -> ws.py resize). So while a
            # tile is attached the live width IS the shrunk width, and a client that reads
            # "native geometry" off pane_width silently records the shrunk value instead.
            #
            # That is a real corruption, not a cosmetic one: on RE-attach the client sizes
            # its buffer to that stale value while ptyd replays bytes the app wrote at the
            # spawn width. Every line wraps early, every cursor move after it lands on the
            # wrong row, and text paints over text. Inline apps (claude) never recover from
            # it — they only redraw their bottom region, so mis-wrapped scrollback stays
            # wrong; alt-screen apps merely flicker, because the next SIGWINCH repaints all.
            #
            # ws.py restores the PTY to exactly these numbers on detach, so THIS is what a
            # replay is written for. Clients must size the re-attach buffer from here.
            "pane_spawn_width": config.PANE_SPAWN_COLS,
            "pane_spawn_height": config.PANE_SPAWN_ROWS,
            # extra ptyd fields (harmless to existing consumers; useful to the new UI).
            # agent_kind re-derived so a wavefront soldier gets its own kind (not generic "shell").
            "agent_kind": _agent_kind_of(s),
            "alive": s.get("alive", True),
            # A retained ptyd row with alive=false is a positively observed process exit:
            # CLOSED when a client asked ptyd to end it (close_requested_at), otherwise an
            # unexpected exit. Keep the gallery's historical visual_state="exited", but expose
            # the terminal lifecycle truth explicitly to /api/terminals and the recorder.
            "lifecycle_state": (
                "open" if s.get("alive", True)
                else "closed" if s.get("close_requested_at") else "crashed"),
            "exit_code": s.get("exit_code"),
            "close_requested_at": s.get("close_requested_at"),
            # cwd + created_at feed the pane-recorder registry ("what was started in
            # what panel": crew_id inference + started_at) — straight from the ptyd row.
            # pid completes the chat-history identity link (pane_id|pid|start) so a recording's
            # page can resolve its send-box-driven chat even after the pane has closed.
            "cwd": s.get("cwd"),
            "created_at": s.get("created_at"),
            "pid": s.get("pid"),
            # ptyd's own output clock (epoch s of the last PTY byte): the archive sweep's
            # activity pre-gate — an idle pane skips its captures ENTIRELY (antigravity's
            # full-ring strip is the heaviest capture of any CLI and ran every ~8s per pane).
            "last_activity": s.get("last_activity"),
        })
    return panes


# --- capture ----------------------------------------------------------------

def capture_fresh_seq(target):
    """``(text, read number)``: the session's full-ring strip (what the history pass hands the
    recorder), read from ptyd NOW — never from the strip memo or a tick's shared read — in this
    pane's read order (see STRIP READ ORDER). The close takes it just before its kill.

    It is NOT stored in the shared capture cache (audit rework #6): it is the close's own read.
    It waits for the pane's read lock as long as one ptyd read can take. ``("", None)`` on
    failure."""
    if target is None:
        return "", None
    out, seq, _busy = _strip_read(str(target), _PTYD_TIMEOUT_S + 1.0)
    return out, seq


def capture(target, *, lines=None, scrollback=None) -> str:
    """The session's recent output, RENDERED to clean text.

    target is a ptyd session id (== addr == pane_id). ptyd renders the raw PTY byte
    stream through a terminal emulator: the visible screen (default) or, when
    `scrollback` is requested, the ANSI-stripped history (so older session-id markers /
    fingerprints are still findable).

    `scrollback` IS A BOOLEAN. Any non-None value selects the history; the magnitude is
    never read, so 1 and 400 return the same bytes and 0 is not "no history" — this
    function tests `is not None`, three lines down. The docstring used to say the count
    was "advisory", which reads as "honoured approximately" and is how a tail-cap model
    got built from it: that model invented one CLI's worth of failures in an offline
    measurement and sextupled another's. `lines` is the row budget and it is real: if
    given, return only the LAST `lines` lines. "" on any failure.
    """
    if target is None:
        return ""
    render = "strip" if scrollback is not None else "screen"
    # A recent full-ring strip may come from the memo; a screen is read fresh — except inside a
    # background ``capture_tick``, which shares reads by the stricter rules above.
    out = _capture_text(str(target), render)
    if not out:
        return ""
    if lines is not None:
        try:
            n = int(lines)
        except (TypeError, ValueError):
            return out
        if n <= 0:
            return ""
        tail = out.splitlines()[-n:]
        return "\n".join(tail)
    return out


#: A per-thread override of :data:`_PTYD_TIMEOUT_S` for :func:`capture_checked` — set only by
#: :func:`read_timeout` (the send gate's RETRIED read waits longer on each try).
_READ_TIMEOUT = threading.local()


@contextlib.contextmanager
def read_timeout(seconds: float):
    """Inside this block, :func:`capture_checked` on THIS thread waits up to ``seconds`` for ptyd
    (card send-gate-finish-the-train-s-own-send: the send gate retries a slow read with a longer
    limit; every other read keeps :data:`_PTYD_TIMEOUT_S`)."""
    prev = getattr(_READ_TIMEOUT, "s", None)
    _READ_TIMEOUT.s = float(seconds)
    try:
        yield
    finally:
        _READ_TIMEOUT.s = prev


#: A per-thread bound on what :func:`capture_checked` reads: the screen's last ``n`` rows of TEXT
#: (set only by :func:`read_rows` — the send gate's bounded read).
_READ_ROWS = threading.local()


@contextlib.contextmanager
def read_rows(rows: Optional[int]):
    """Inside this block, :func:`capture_checked` on THIS thread asks ptyd for (and keeps) only the
    screen's last ``rows`` rows that hold text, down to its end (``None``: the whole screen) — the
    send gate reads no more than it checks (card send-gate-finish-the-train-s-own-send)."""
    prev = getattr(_READ_ROWS, "n", None)
    _READ_ROWS.n = int(rows) if rows else None
    try:
        yield
    finally:
        _READ_ROWS.n = prev


#: A per-thread request that :func:`capture_checked` asks ptyd to keep its GUARD SCREEN (the
#: recovery's final look — :func:`read_guard`).
_READ_GUARD = threading.local()


@contextlib.contextmanager
def read_guard():
    """Inside this block, :func:`capture_checked` on THIS thread asks ptyd to keep the screen it
    renders as the session's guard screen (``ptyd_client.last_snapshot_guard`` names it): an
    engine finishing its own send commits its Enter against it (card send-gate-finish-the-train-s-
    own-send)."""
    prev = getattr(_READ_GUARD, "on", False)
    _READ_GUARD.on = True
    try:
        yield
    finally:
        _READ_GUARD.on = prev


def _text_tail(text: str, rows: int) -> str:
    """``text`` from its ``rows``-th last non-blank row down to the end (ptyd's own cut)."""
    lines = text.splitlines()
    seen = 0
    for k in range(len(lines) - 1, -1, -1):
        if lines[k].strip():
            seen += 1
            if seen == rows:
                return "\n".join(lines[k:])
    return text


def capture_checked(target, *, lines=None) -> Optional[str]:
    """The visible screen like :func:`capture` (render=screen, the last ``lines`` rows or all of
    them) — but ``None`` when the screen could NOT be read, instead of ``""``.

    For callers that must not act blind: the send funnel's pop-up guard refuses an automated write
    to a pane whose screen it could not check (ptyd unreachable, a timeout, a non-200), while a
    screen that was read and is blank stays ``""``. ``lines`` is cut HERE, after ptyd rendered the
    whole screen: it narrows what the caller reads, never what ptyd renders."""
    if target is None:
        return None
    timeout = getattr(_READ_TIMEOUT, "s", None) or _PTYD_TIMEOUT_S
    rows = getattr(_READ_ROWS, "n", None)
    if getattr(_READ_GUARD, "on", False):
        out = ptyd_client.snapshot_checked(str(target), timeout=timeout, render="screen",
                                           guard=True)
    elif rows:
        out = ptyd_client.snapshot_checked(str(target), timeout=timeout, render="screen",
                                           tail_rows=rows)
        out = _text_tail(out, rows) if out is not None else None   # an older ptyd: cut here
    else:
        out = ptyd_client.snapshot_checked(str(target), timeout=timeout, render="screen")
    if out is None:
        return None
    if lines is not None:
        n = int(lines)
        return "\n".join(out.splitlines()[-n:]) if n > 0 else ""
    return out


def capture_attrs(target):
    """The session's screen WITH its per-cell attributes — the colour capture path.

    Additive by construction: a new function, never a new mode of ``capture``. The capture path is
    shared by all ten runtimes and is exactly the file class that already caused a regression this
    series, so nothing existing may receive a different value because this exists. Callers that
    want colour ask for colour.

    Returns a ``colour_transcript.PaneRender`` (rows of attribute-carrying cell runs), or ``None``
    when ptyd is down, the session is gone, or pyte is unavailable — every one of which the caller
    must treat as "no colour available, fall back to the shape rules", never as an empty transcript.

    NOT for the sweep. This asks ptyd for the RAW ring and renders it through pyte on this side,
    which is far heavier than the stripped text the archive pass takes every ~8s across every pane.
    It is for an explicit request: the colour classifier's CLI, the live Conversation re-parse, a UI action.
    """
    if target is None:
        return None
    sid = str(target)
    sess = ptyd_client.get_session(sid) or {}
    raw = ptyd_client.snapshot(sid, timeout=_PTYD_TIMEOUT_S, render="raw")
    if not raw:
        return None
    # Render only the TAIL of the ring: pyte reconstructs the same visible screen from the last
    # stretch of bytes (older output has scrolled off the fixed grid), so a bounded tail is
    # byte-identical on screen at a fraction of the parse cost — the 2MB-ring full render was ~2s
    # per Conversation view and made panel clicks lag. See _ATTRS_TAIL_BYTES.
    if len(raw) > _ATTRS_TAIL_BYTES:
        raw = raw[-_ATTRS_TAIL_BYTES:]
    try:
        from . import colour_transcript
        return colour_transcript.render(raw, int(sess.get("cols") or 120),
                                        int(sess.get("rows") or 40))
    except Exception:  # noqa: BLE001 — pyte missing / a malformed ring must degrade, never raise
        return None


# --- D3: content -> session id ---------------------------------------------

def pane_in_mode(target) -> bool:
    """Always False — a raw PTY has no copy-mode/view-mode. Kept so the write path's
    "leave mode before sending" guard remains a harmless no-op."""
    return False


def pane_pid(target) -> Optional[int]:
    """The session's child PID (ptyd `pid`), or None.

    ptyd `pty.fork`s the agent on THIS host, so this is a real local pid — the transcript
    resolver walks /proc from here exactly as before to find the agent's cwd/env. None on
    any error (degrade: the transcript resolver then falls back to capture / transcript_path).
    """
    if target is None:
        return None
    sess = ptyd_client.get_session(str(target))
    if not sess:
        return None
    pid = sess.get("pid")
    try:
        return int(pid) if pid is not None else None
    except (TypeError, ValueError):
        return None


# A single option line in a claude/codex choice prompt:
#   "❯ 1. Yes, commit now"  /  "│   2. No"  /  "  3. Type something"
# Captures (selector?, number, label). Leading box-drawing/indent tolerated.
_OPTION_RE = re.compile(r"^[\s│|]*([❯>])?\s*(\d{1,2})\.\s+(\S.*)$")

# A multi-select option carries a checkbox just after the "N." — either bracketed
# ("[ ]" / "[x]" / "[✔]") or a glyph (◯/◉/☐/☑/▢/◻/◼/■). Captures (token, rest-of-label)
# so the UI shows a clean label and knows the checked state. Presence of ANY checkbox
# on the options is what marks the whole prompt as multi-select (Space toggles, Enter
# submits) rather than single-select (Enter picks the highlighted one).
_CHECKBOX_RE = re.compile(r"^(\[(?:[ xX✔✓•]?)\]|[◯◉☐☑▢◻◼■])\s+(.*)$")
_CHECKED_TOKENS = {"[x]", "[X]", "[✔]", "[✓]", "[•]", "◉", "☑", "◼", "■"}

# A multi-select form may end with a non-numbered confirm affordance the ❯ can land on:
#   "❯    Next"  /  "  Submit"  /  "❯ Done". Detected so the UI offers a real Submit.
_SUBMIT_RE = re.compile(r"^[\s│|]*([❯>])?\s*(Next|Submit|Done|Continue|Confirm)\s*$", re.IGNORECASE)


def is_prompt(text: str) -> bool:
    """True if the capture tail looks like an interactive prompt awaiting the operator
    (same heuristic as the ASKING state). Used to gate the clickable answer bar so it
    follows the LIVE screen, not the slower per-pane state poll."""
    return bool(_ASKING_RE.search(text or ""))


def _is_prompt_chrome(s: str) -> bool:
    """A capture line that is NOT the question: separators, the tab/checkbox row, the
    footer affordance line. Used to find the question text above the options."""
    if not s:
        return True
    if set(s) <= set("─━—-│|═ ·"):                       # separator rule
        return True
    if any(g in s for g in ("☐", "☑", "✔", "✓", "▢", "◻", "◼", "■")):  # tab/checkbox row
        return True
    low = s.lower()
    if "to navigate" in low or "to select" in low or "to cancel" in low or "auto mode on" in low:
        return True
    return False


def parse_prompt(text: str) -> Optional[dict]:
    """Parse a choice prompt out of a pane capture so the UI can offer the options.

    Returns {"question": str, "options": [{"n","label","selected"}...],
             "current": <0-based index of the ❯-highlighted option>} or None when the
    tail isn't a numbered menu. ``question`` is the prose line(s) above the options (the
    actual ask, e.g. "What art for Codex right now?") — it lives only in the live TUI
    (not the transcript), so surfacing it is what lets the UI show the real question.
    Pure read-only string parsing; relative arrow-nav uses ``current``.
    """
    if not text:
        return None
    lines = text.splitlines()
    options = []
    current = 0
    first_idx = None
    multi = False
    submit = False          # a Next/Submit/Done affordance is present
    submit_selected = False  # …and the ❯ cursor is sitting on it
    for i, line in enumerate(lines):
        m = _OPTION_RE.match(line)
        if not m:
            # Not a numbered option — but it may be the multi-select confirm row
            # ("❯ Next" / "Submit"). Only counts once we've started a menu.
            sm = _SUBMIT_RE.match(line)
            if sm and options:
                submit = True
                if sm.group(1):
                    submit_selected = True
            continue
        sel, num, label = m.group(1), m.group(2), m.group(3)
        # numbers must be the consecutive 1,2,3… of a menu, not arbitrary "1." prose
        if int(num) != len(options) + 1:
            options = []   # restart: only a clean consecutive run counts
            current = 0
            first_idx = None
            multi = False
            submit = False
            submit_selected = False
            if int(num) != 1:
                continue
        if not options:
            first_idx = i
        if sel:
            current = len(options)
        # A leading checkbox marks this as a multi-select option; strip it from the
        # label and record the checked state so the UI can show + toggle it.
        checked = False
        cb = _CHECKBOX_RE.match(label.strip())
        if cb:
            multi = True
            checked = cb.group(1) in _CHECKED_TOKENS
            label = cb.group(2)
        options.append({"n": int(num), "label": label.strip()[:80],
                        "selected": bool(sel), "checked": checked})
    if len(options) < 2:
        return None
    # When the ❯ sits on the Submit row (not a numbered option), point `current` one
    # past the last option so relative arrow-nav from there is computed correctly.
    if submit_selected:
        current = len(options)

    # Question = the contiguous prose block just above the first option (skip the
    # tab/checkbox row, separators, and the footer).
    question = ""
    if first_idx:
        i = first_idx - 1
        while i >= 0 and _is_prompt_chrome(lines[i].strip()):
            i -= 1
        q = []
        while i >= 0:
            s = lines[i].strip()
            if not s or _is_prompt_chrome(s):
                break
            q.append(s)
            i -= 1
        q.reverse()
        question = " ".join(q)[:200]

    return {"question": question, "options": options, "current": current,
            "multi": multi, "submit": submit}


# --- D5: per-pane state heuristic ------------------------------------------

class PaneState:
    """Tracks each pane's tail hash across polls to derive PROCESSING/IDLE/WAITING.

    Octogent's detector is streaming; we only have poll snapshots, so for IDLE we hash
    the pane tail each poll and remember when the hash last changed (D5). State, per poll:
      * the runtime's interrupt/cancel affordance is present -> PROCESSING
      * a question/approval prompt is on screen              -> ASKING (needs operator)
      * tail hash unchanged for >= config.IDLE_MS            -> IDLE
      * otherwise (tail changed recently)                   -> WAITING
    `now` is a float epoch-seconds value supplied by the caller (testable).
    """

    def __init__(self) -> None:
        # target(str) -> {"hash": str, "last_change_ts": float}
        self._panes: dict[str, dict] = {}

    @staticmethod
    def _tail_hash(text: str) -> str:
        return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()

    @staticmethod
    def _tool_call_key(call) -> tuple[str, str]:
        if isinstance(call, dict):
            return (
                str(call.get("tool") or "").strip(),
                str(call.get("target") or "").strip(),
            )
        return (str(call or "").strip(), "")

    @classmethod
    def _tool_call_counts(cls, calls) -> dict[tuple[str, str], int]:
        counts: dict[tuple[str, str], int] = {}
        for call in calls or []:
            key = cls._tool_call_key(call)
            if not key[0] and not key[1]:
                continue
            counts[key] = counts.get(key, 0) + 1
        return counts

    @staticmethod
    def _new_lines_since_baseline(baseline_text: str, current_text: str) -> list[str] | None:
        baseline = (baseline_text or "").splitlines()
        current = (current_text or "").splitlines()
        if not baseline:
            return current
        if len(current) >= len(baseline) and current[:len(baseline)] == baseline:
            return current[len(baseline):]
        max_overlap = min(len(baseline), len(current))
        for n in range(max_overlap, 0, -1):
            if baseline[-n:] == current[:n]:
                return current[n:]
        return None

    @staticmethod
    def _extract_tool_calls(kind: str, lines: list[str]):
        if not kind:
            return None
        try:
            from . import history_extractors
            pair = history_extractors.extractors_for(kind)
            if pair is None:
                return None
            tool_fn, _code_fn = pair
            return tool_fn(lines or []) or []
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _has_extractor(kind: str) -> bool:
        """True if `kind` supplies tool evidence FROM THE LIVE SCREEN for the state machine.

        Kinds in config.SCREEN_TOOL_BLIND_KINDS return False even though ``extractors_for`` knows
        them, because their tools aren't on the screen the state machine reads: qwen repaints each
        tool line off-screen (its store is fed from the scrollback strip), and grok reports a write
        only LATE, in flickery reply prose. Both must footer-promote to 'working' or the tool-driven
        PROCESSING gate strands them on 'thinking' the whole turn (issue #2). A kind with no
        extractor at all also returns False."""
        k = (kind or "").lower()
        if not k or k in getattr(config, "SCREEN_TOOL_BLIND_KINDS", set()):
            return False
        try:
            from . import history_extractors
            return history_extractors.extractors_for(k) is not None
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _has_work_activity(kind: str, text: str) -> bool:
        """True if `kind`'s rendered screen shows it ACTIVELY running tools via a collapsed progress
        line the per-call extractor can't read (claude's "Reading 1 file, running 4 shell commands…").
        Lets a prompted pane flip to 'working' the instant a tool runs, not after the grace fallback."""
        pat = _WORK_ACTIVITY_PATTERNS.get(kind or "")
        return bool(pat and pat.search(text or ""))

    @staticmethod
    def _is_buffered_runtime(kind: str) -> bool:
        """True for runtimes that emit nothing to the screen mid-turn (wavefront): their reply is a
        blocking call printed all at once, so screen-stability alone must NOT settle a prompted pane
        to idle — only an explicit turn-DONE marker (or THINKING_TIMEOUT_S) may."""
        return (kind or "") in _BUFFERED_OUTPUT_RUNTIMES

    @staticmethod
    def _buffered_turn_done(kind: str, text: str) -> bool:
        """True if a buffered-output runtime's screen shows a turn-DONE marker (✓ done / a fresh
        ◆<model>› prompt / the Ready hint) — the signal that it has stopped generating."""
        pat = _BUFFERED_DONE_PATTERNS.get(kind or "")
        return bool(pat and pat.search(text or ""))

    @classmethod
    def _has_new_tool_call(cls, kind: str, baseline_text: str, current_text: str) -> bool:
        new_lines = cls._new_lines_since_baseline(baseline_text, current_text)
        if new_lines is not None:
            return bool(cls._extract_tool_calls(kind, new_lines))

        current_calls = cls._extract_tool_calls(kind, (current_text or "").splitlines())
        if not current_calls:
            return False
        baseline_calls = cls._extract_tool_calls(kind, (baseline_text or "").splitlines()) or []
        baseline_counts = cls._tool_call_counts(baseline_calls)
        for key, count in cls._tool_call_counts(current_calls).items():
            if count > baseline_counts.get(key, 0):
                return True
        return False

    def update(self, target, now, *, dead: bool = False, kind: str = "") -> str:
        """Capture the pane tail and return "PROCESSING" | "IDLE" | "WAITING".

        Also tracks, per pane (IN MEMORY only — no disk, keeps the read-only invariant):
          * `state` / `state_since`: the current state and the `now` at which it BEGAN
            (updated only on a real transition) — so callers can show "working 2m13s".
          * `history`: a capped ring of recent `(state, ts)` transitions.
        Use `state_since(target)` / `history(target)` to read these back.
        """
        key = str(target)
        # OpenCode centers its canvas above the normal tail; other runtimes retain the bounded tail.
        text = capture(target, lines=_state_capture_lines(target))
        # Antigravity's kitty keyboard-mode reports can grow by one rendered ``1;1u`` fragment
        # every repaint even while the pane is completely idle.  Hashing that protocol noise as
        # screen activity strands the robot in working forever.  The same shape-aware sanitizer
        # used by composer readiness removes only terminal controls; genuine drafts, replies,
        # questions and busy markers remain significant to every state check below.
        text = terminal_protocol.strip_keyboard_residue(text)
        # A short direct-terminal Antigravity turn can draw and clear its busy frame entirely
        # between this sensor's 10-second polls.  Its stripped PTY ring retains repaint history,
        # so remember a bounded marker token and treat only an ADVANCE as one processing sample.
        # The first observation seeds the baseline: restarting the observatory beside an old pane
        # must never replay all of that pane's historical turns as current work.
        busy_history_token = None
        if str(kind or "").strip().lower() in ("antigravity", "agy"):
            try:
                history = capture(target, scrollback=config.LIVE_PANE_SCROLLBACK)
                if history:
                    busy_history_token = _antigravity_busy_history_token(history)
            except Exception:  # noqa: BLE001 — history is an additive signal, never required
                busy_history_token = None

        # PROCESSING short-circuits the idle bookkeeping but we still record the hash
        # so the idle timer is fresh the moment processing stops.
        h = self._tail_hash(text)
        rec = self._panes.get(key)
        is_new = rec is None
        if is_new:
            # First sight: seed the timer at `now`; treat as a just-changed pane.
            rec = {"hash": h, "last_change_ts": now, "last_activity_at": now,
                   "state": None, "state_since": now, "history": [],
                   "visual_state": None, "visual_since": now, "visual_history": [],
                   "visual_reason": "first_seen", "prompt_submitted_at": None,
                   "prompt_input_seq": None, "prompt_input_source": "",
                   "status_input_seq_seen": 0,
                   "prompt_baseline_hash": None, "prompt_baseline_text": "",
                   "prompt_observation_hash": None,
                   "work_started_at": None, "dead": False,
                   "busy_history_token": busy_history_token}
            self._panes[key] = rec
        elif h != rec["hash"]:
            rec["hash"] = h
            rec["last_change_ts"] = now
            rec["last_activity_at"] = now
        rec["dead"] = bool(dead)

        history_processing = False
        if not is_new and busy_history_token is not None:
            previous = rec.get("busy_history_token")
            if previous is not None:
                history_processing = _antigravity_busy_history_advanced(
                    previous, busy_history_token)
            rec["busy_history_token"] = busy_history_token

        # wavefront prints nothing while the model generates (_BUFFERED_OUTPUT_RUNTIMES): a pane
        # bound to its own transcript is PROCESSING exactly while the latest turn has no close.
        wavefront_bound = str(kind or "").strip().lower() == "wavefront" \
            and wavefront_session.bound(target)
        if _processing_re_for(target).search(text) or history_processing:
            state = "PROCESSING"
        elif _ASKING_RE.search(text):
            # Paused on a question/approval prompt — the operator needs to answer.
            state = "ASKING"
        else:
            try:
                idle_ms = (now - rec["last_change_ts"]) * 1000.0
            except (TypeError, ValueError):
                idle_ms = 0.0
            state = "IDLE" if idle_ms >= config.IDLE_MS else "WAITING"
        if wavefront_bound and state != "ASKING" and wavefront_session.turn_open(target):
            state = "PROCESSING"

        # Transition tracking: stamp `state_since` only when the state actually CHANGES,
        # so the duration grows monotonically while a state persists.
        if rec.get("state") != state:
            prev = rec.get("state")
            # `finished_at`: when a pane LEAVES processing (a turn just finished). Unlike
            # state_since this is NOT reset by the IDLE<->WAITING flicker from footer
            # ticks, so callers can order panes by "last finished" stably.
            if prev == "PROCESSING" and state != "PROCESSING":
                rec["finished_at"] = now
            rec["state"] = state
            rec["state_since"] = now
            hist = rec.setdefault("history", [])
            hist.append({"state": state, "ts": now})
            cap = getattr(config, "STATE_HISTORY_CAP", 30)
            if len(hist) > cap:
                del hist[: len(hist) - cap]

        # Canonical visual state. Raw WAITING remains a short tail-settle sensing
        # state; it never means that operator attention is required.
        #
        # Provider completion is a PLAIN FACT from the provider-owned registry.  Entry is a
        # separate status-owned read of ptyd's committed ledger: it must work before binding and
        # for a screen fallback, without making the coordinator import or name this state machine.
        # ``input_seq`` joins the two facts and is also the exactly-once status-stamp identity.
        provider_observation = (wavefront_session.status_observation(key) if wavefront_bound
                                else _provider_turn_observation(key))
        input_observation = (
            _committed_status_input_observation(key)
            if str(kind or "").strip().lower() in _STATUS_LEDGER_KINDS else None
        )
        current_visual = rec.get("visual_state")
        latest_input = ((input_observation or {}).get("latest_input")
                        if isinstance(input_observation, dict) else None)
        if latest_input is None and isinstance(provider_observation, dict):
            # Compatibility with tests and an older observation seam that returned the joined
            # fields. Production reads them through the binding-independent status seam above.
            latest_input = provider_observation.get("latest_input")
        if current_visual == "thinking" and rec.get("prompt_submitted_at") is not None \
                and rec.get("prompt_input_seq") is None and isinstance(latest_input, dict) \
                and latest_input.get("input_source") == "observatory_sendbox":
            # Compatibility for an in-process send hook that predates the optional identity
            # keywords: accept only a sendbox event at/after this latch, never an old direct turn.
            try:
                event_at = float(latest_input.get("at"))
                submitted_at = float(rec.get("prompt_submitted_at"))
            except (TypeError, ValueError):
                event_at = submitted_at = -1.0
            if event_at >= submitted_at - 1.0:
                rec["prompt_input_seq"] = latest_input.get("input_seq")
                rec["prompt_input_source"] = "observatory_sendbox"
                input_seq = latest_input.get("input_seq")
                if isinstance(input_seq, int) and not isinstance(input_seq, bool):
                    rec["status_input_seq_seen"] = max(
                        int(rec.get("status_input_seq_seen") or 0), input_seq)

        recorded_turn = ((provider_observation or {}).get("recorded_turn")
                         if isinstance(provider_observation, dict) else None)
        latest_direct = ((input_observation or {}).get("latest_direct_terminal")
                         if isinstance(input_observation, dict) else None)
        if latest_direct is None and isinstance(provider_observation, dict):
            latest_direct = provider_observation.get("latest_direct_terminal")
        direct_prompt_latched = False
        completed_direct_latched = False
        if isinstance(latest_direct, dict):
            direct_seq = latest_direct.get("input_seq")
            seen_seq = rec.get("status_input_seq_seen") or 0
            if isinstance(direct_seq, int) and not isinstance(direct_seq, bool) \
                    and direct_seq > seen_seq:
                rec["status_input_seq_seen"] = direct_seq
                completed_seq = (recorded_turn or {}).get("input_seq") \
                    if isinstance(recorded_turn, dict) else None
                try:
                    direct_age = max(0.0, float(now) - float(latest_direct.get("at")))
                except (TypeError, ValueError):
                    direct_age = float("inf")
                just_completed = (
                    completed_seq == direct_seq
                    and direct_age <= getattr(config, "THINKING_TIMEOUT_S", 45.0)
                )
                # Only an OPEN direct turn starts a new busy animation.  If Observatory was
                # restarted after both sides were already durable, seeding `seen` is enough and
                # no historical reply is replayed as current work.  A very short turn can finish
                # between polls; latch that FRESH completed event for one observation so door 2
                # still reports busy, then consume its completion on the next read/tick.
                if direct_age <= getattr(config, "THINKING_TIMEOUT_S", 45.0) \
                        and (not isinstance(completed_seq, int) or direct_seq > completed_seq
                             or just_completed) \
                        and current_visual not in ("thinking", "working") \
                        and not dead and state != "ASKING":
                    try:
                        submitted_at = min(float(now), float(latest_direct.get("at")))
                    except (TypeError, ValueError):
                        submitted_at = float(now)
                    self._latch_prompt(
                        rec, now, text, submitted_at=submitted_at,
                        input_seq=direct_seq, source="direct_terminal",
                        reason="direct_terminal_prompt")
                    current_visual = "thinking"
                    direct_prompt_latched = True
                    completed_direct_latched = just_completed
        thinking_prompt_active = (
            current_visual == "thinking" and rec.get("prompt_submitted_at") is not None
        )
        provider_prompt_active = bool(
            isinstance(provider_observation, dict)
            and rec.get("prompt_submitted_at") is not None
            and isinstance(rec.get("prompt_input_seq"), int)
            and not isinstance(rec.get("prompt_input_seq"), bool)
        )
        tool_observed = False
        if thinking_prompt_active or provider_prompt_active:
            tool_observed = self._has_new_tool_call(
                kind, rec.get("prompt_baseline_text") or "", text
            ) or self._has_work_activity(kind, text)
        provider_turn_recorded = bool(
            provider_prompt_active
            and isinstance(recorded_turn, dict)
            and recorded_turn.get("input_seq") == rec.get("prompt_input_seq")
            and (not rec.get("prompt_input_source")
                 or recorded_turn.get("input_source") == rec.get("prompt_input_source"))
            and (not isinstance((latest_input or {}).get("input_seq"), int)
                 or isinstance((latest_input or {}).get("input_seq"), bool)
                 or (latest_input or {}).get("input_seq") <= rec.get("prompt_input_seq"))
        )
        if dead:
            visual, reason = "exited", "pane_exited"
        elif state == "ASKING":
            visual, reason = "waiting", "operator_attention"
        elif current_visual == "working" and provider_turn_recorded:
            # The coordinator has joined a complete provider reply to THIS exact committed
            # prompt, and the ledger proves no newer prompt is open.  That is stronger evidence
            # than a quiet screen: finish immediately while keeping the deliberate badge dwell.
            visual, reason = "finished", "provider_turn_recorded"
            rec["finished_at"] = now
            rec["last_activity_at"] = now
            self._clear_prompt(rec)
        elif current_visual == "thinking" and provider_prompt_active and tool_observed:
            # First tool evidence promotes thinking immediately. Keep the provider prompt identity
            # through working: only the coordinator's later fact for this exact turn may bypass
            # WORK_SETTLE_S; quiet inter-tool gaps still cannot. Once working, screen changes alone
            # refresh the ordinary stability timer instead of repeatedly re-promoting old tool rows.
            visual, reason = "working", "tool_call_observed"
            rec["work_started_at"] = rec.get("work_started_at") or now
        elif provider_turn_recorded and not tool_observed and not completed_direct_latched:
            # Positive end-of-turn evidence outranks screen stability and a stale busy footer.
            # A tool observation still wins above: its working/finished path (including the
            # display window) is a separate, hard-won state contract.
            visual, reason = "idle", "provider_turn_recorded"
            self._clear_prompt(rec)
            rec["last_activity_at"] = now
        elif state == "PROCESSING":
            # HOLD on thinking only when (a) the runtime has SCREEN tool evidence (qwen repaints its
            # tool lines off-screen, grok reports writes only in late flickery prose -> both are
            # screen-tool-blind and footer-promote, issue #2) AND (b) we're still inside a short grace
            # window. A
            # pane that has been BUSY (footer present) past the grace with no tool detected is WORKING,
            # not thinking: claude renders tools as a COLLAPSED summary ("Reading 2 files, running 1
            # shell command…") and scrolls the individual ⏺ lines off the 30-line tail, so its
            # extractor can miss them for an entire (minutes-long) turn and would otherwise strand it
            # on "thinking 3m21s" while it is clearly working.
            busy_for = now - float(rec.get("prompt_submitted_at") or now)
            within_grace = busy_for < getattr(config, "PROCESSING_THINKING_GRACE_S", 10.0)
            if thinking_prompt_active and not tool_observed and self._has_extractor(kind) and within_grace:
                visual, reason = "thinking", "processing_without_tools"
            else:
                visual = "working"
                reason = ("tool_call_observed" if tool_observed else
                          "processing_marker_history" if history_processing else
                          "processing_marker")
                rec["work_started_at"] = rec.get("work_started_at") or now
                if not provider_prompt_active:
                    self._clear_prompt(rec)
                # A provider-bound marker or tool row is screen evidence that work began, not that
                # it ended. Keep the exact prompt identity across promotion so only the matching
                # provider fact can bypass the stability window.
        elif thinking_prompt_active:
            elapsed = max(0.0, now - rec["prompt_submitted_at"])
            stable_anchor = max(
                float(rec.get("last_change_ts") or now),
                float(rec.get("prompt_submitted_at") or now),
            )
            stable_for = max(0.0, now - stable_anchor)
            if tool_observed:
                visual, reason = "working", "tool_call_observed"
                rec["work_started_at"] = now
                self._clear_prompt(rec)
            elif stable_for >= getattr(config, "WORK_SETTLE_S", 20.0) and (
                not self._is_buffered_runtime(kind) or self._buffered_turn_done(kind, text)
            ):
                # Buffered runtimes (wavefront) print nothing mid-turn, so a stable screen does NOT mean
                # the turn ended — only settle them on an explicit DONE marker; otherwise they ride the
                # THINKING_TIMEOUT_S cap below so a working pane isn't falsely flipped to idle (issue #1).
                visual, reason = "idle", "thinking_settled_without_tools"
                self._clear_prompt(rec)
            elif elapsed >= getattr(config, "THINKING_TIMEOUT_S", 45.0):
                visual, reason = "idle", "thinking_timeout"
                self._clear_prompt(rec)
            elif h != rec.get("prompt_baseline_hash"):
                observed = rec.get("prompt_observation_hash")
                if observed is None:
                    # The first changed frame commonly contains only the echoed user
                    # prompt. Plain replies without tool calls remain thinking until settled.
                    rec["prompt_observation_hash"] = h
                    visual, reason = "thinking", "prompt_echo_observed"
                elif h != observed:
                    rec["prompt_observation_hash"] = h
                    visual, reason = "thinking", "awaiting_tool_or_settle"
                else:
                    visual, reason = "thinking", "awaiting_work_evidence"
            else:
                visual = "thinking"
                reason = "direct_terminal_prompt" if direct_prompt_latched else "prompt_submitted"
        elif current_visual == "working":
            # Stay in "working" until the tail-hash has been continuously stable for
            # WORK_SETTLE_S seconds.  This absorbs inter-tool-call pauses (2-10 s)
            # where the terminal goes quiet mid-turn but the turn is still running.
            stable_for = max(0.0, now - rec.get("last_change_ts", now))
            settle_s = getattr(config, "WORK_SETTLE_S", 20.0)
            if stable_for < settle_s:
                visual, reason = "working", "settling"
            else:
                visual, reason = "finished", "work_settled"
                rec["finished_at"] = now
                rec["last_activity_at"] = now
        elif (current_visual == "finished" and rec.get("finished_at") is not None
              and now - rec["finished_at"] < getattr(config, "FINISHED_DISPLAY_S", 12.0)):
            visual, reason = "finished", "finished_display_window"
        else:
            inactive = max(0.0, now - rec.get("last_activity_at", now))
            if inactive >= getattr(config, "LONG_IDLE_S", 180.0):
                visual, reason = "long_idle", "settled_long_idle"
            else:
                visual, reason = "idle", "settled_idle"
        self._set_visual(rec, visual, now, reason)

        # Backstop: ptyd session ids are never reused, so without pruning `_panes` would grow
        # one record per pane EVER seen. When we add a new key, evict the least-recently
        # changed records (almost always closed panes) back down to the cap.
        if is_new:
            self._evict_over_cap(protect=key)

        return state

    def _set_visual(self, rec: dict, state: str, now: float, reason: str) -> None:
        if rec.get("visual_state") != state:
            rec["visual_state"] = state
            rec["visual_since"] = now
            hist = rec.setdefault("visual_history", [])
            hist.append({"state": state, "ts": now, "reason": reason})
            cap = getattr(config, "STATE_HISTORY_CAP", 30)
            if len(hist) > cap:
                del hist[: len(hist) - cap]
        rec["visual_reason"] = reason

    @staticmethod
    def _clear_prompt(rec: dict) -> None:
        rec["prompt_submitted_at"] = None
        rec["prompt_input_seq"] = None
        rec["prompt_input_source"] = ""

    def _latch_prompt(self, rec: dict, now: float, baseline_text: str, *,
                      submitted_at: float | None = None, input_seq=None,
                      source: str = "", reason: str = "prompt_submitted") -> None:
        baseline_hash = self._tail_hash(baseline_text or "")
        rec["prompt_submitted_at"] = now if submitted_at is None else submitted_at
        rec["prompt_input_seq"] = input_seq
        rec["prompt_input_source"] = str(source or "")
        if isinstance(input_seq, int) and not isinstance(input_seq, bool) and input_seq > 0:
            rec["status_input_seq_seen"] = max(
                int(rec.get("status_input_seq_seen") or 0), input_seq)
        rec["prompt_baseline_hash"] = baseline_hash
        rec["prompt_baseline_text"] = baseline_text or ""
        rec["prompt_observation_hash"] = None
        rec["work_started_at"] = None
        rec["last_activity_at"] = now
        self._set_visual(rec, "thinking", now, reason)

    def mark_prompt_submitted(self, target, now, baseline_text: str, *,
                              input_seq=None, source: str = "") -> None:
        """Latch a confirmed prompt send in this pane's existing bounded record."""
        key = str(target)
        baseline_hash = self._tail_hash(baseline_text or "")
        rec = self._panes.get(key)
        if rec is None:
            rec = {
                "hash": baseline_hash, "last_change_ts": now, "last_activity_at": now,
                "state": None, "state_since": now, "history": [],
                "visual_state": None, "visual_since": now, "visual_history": [],
                "finished_at": None, "prompt_observation_hash": None,
                "work_started_at": None, "prompt_input_seq": None,
                "prompt_input_source": "", "status_input_seq_seen": 0,
            }
            self._panes[key] = rec
            self._evict_over_cap(protect=key)
        if isinstance(input_seq, int) and not isinstance(input_seq, bool) and input_seq > 0 \
                and input_seq <= int(rec.get("status_input_seq_seen") or 0):
            # The send hook and its ledger row describe one submission. A replay of that exact
            # committed identity must not restart thinking's clock or extend the settle window.
            return
        self._latch_prompt(
            rec, now, baseline_text, input_seq=input_seq, source=source,
            reason="prompt_submitted")

    def refresh_provider_signal(self, target, now: float, *, kind: str = "", dead=False) -> bool:
        """Consume only the additive provider signal between full screen-state sweeps.

        ``/api/terminals`` is polled more frequently than the heavyweight rendered-screen pass.
        Reading the already-published registry fact here prevents that scheduling difference from
        adding another ten seconds to a completed turn.  A new direct-terminal ledger event is
        also latched here; capture is paid once, only for that new event, so its tool baseline is
        honest. The ledger entry read is independent of provider binding; the completion fact is
        still provider-only.
        """
        key = str(target)
        rec = self._panes.get(key)
        if rec is None:
            return False
        observation = _provider_turn_observation(key)
        input_observation = (
            _committed_status_input_observation(key)
            if str(kind or "").strip().lower() in _STATUS_LEDGER_KINDS else None
        )
        if not isinstance(observation, dict) and not isinstance(input_observation, dict):
            return False
        fact = observation.get("recorded_turn") if isinstance(observation, dict) else None
        latest_input = (input_observation or {}).get("latest_input") \
            if isinstance(input_observation, dict) else None
        latest_direct = (input_observation or {}).get("latest_direct_terminal") \
            if isinstance(input_observation, dict) else None
        if isinstance(observation, dict):
            if latest_input is None:
                latest_input = observation.get("latest_input")
            if latest_direct is None:
                latest_direct = observation.get("latest_direct_terminal")
        if isinstance(latest_direct, dict):
            direct_seq = latest_direct.get("input_seq")
            seen_seq = rec.get("status_input_seq_seen") or 0
            if isinstance(direct_seq, int) and not isinstance(direct_seq, bool) \
                    and direct_seq > seen_seq:
                rec["status_input_seq_seen"] = direct_seq
                completed_seq = fact.get("input_seq") if isinstance(fact, dict) else None
                try:
                    direct_age = max(0.0, float(now) - float(latest_direct.get("at")))
                except (TypeError, ValueError):
                    direct_age = float("inf")
                fresh = direct_age <= getattr(config, "THINKING_TIMEOUT_S", 45.0)
                if fresh and (not isinstance(completed_seq, int) or direct_seq > completed_seq
                              or direct_seq == completed_seq) \
                        and rec.get("visual_state") not in ("thinking", "working") \
                        and not dead and rec.get("state") != "ASKING":
                    try:
                        baseline = capture(key, lines=_state_capture_lines(key)) or ""
                        baseline = terminal_protocol.strip_keyboard_residue(baseline)
                    except Exception:  # noqa: BLE001 — baseline loss keeps the signal additive
                        baseline = ""
                    try:
                        submitted_at = min(float(now), float(latest_direct.get("at")))
                    except (TypeError, ValueError):
                        submitted_at = float(now)
                    self._latch_prompt(
                        rec, now, baseline, submitted_at=submitted_at,
                        input_seq=direct_seq, source="direct_terminal",
                        reason="direct_terminal_prompt")
                    return True              # expose one busy observation before same-tick settle

        if rec.get("prompt_submitted_at") is None or not isinstance(fact, dict) \
                or not isinstance(rec.get("prompt_input_seq"), int) \
                or fact.get("input_seq") != rec.get("prompt_input_seq") \
                or (rec.get("prompt_input_source")
                    and fact.get("input_source") != rec.get("prompt_input_source")) \
                or (isinstance((latest_input or {}).get("input_seq"), int)
                    and not isinstance((latest_input or {}).get("input_seq"), bool)
                    and (latest_input or {}).get("input_seq") > rec.get("prompt_input_seq")):
            return False
        if rec.get("visual_state") == "working":
            self._clear_prompt(rec)
            rec["finished_at"] = now
            rec["last_activity_at"] = now
            self._set_visual(rec, "finished", now, "provider_turn_recorded")
            return True
        try:
            text = capture(key, lines=_state_capture_lines(key)) or ""
            text = terminal_protocol.strip_keyboard_residue(text)
        except Exception:  # noqa: BLE001 — the provider fact remains sufficient for plain reply
            text = ""
        tool_observed = self._has_new_tool_call(
            kind, rec.get("prompt_baseline_text") or "", text
        ) or self._has_work_activity(kind, text)
        if tool_observed:
            rec["work_started_at"] = now
            self._set_visual(rec, "working", now, "tool_call_observed")
        else:
            self._clear_prompt(rec)
            rec["last_activity_at"] = now
            self._set_visual(rec, "idle", now, "provider_turn_recorded")
        return True

    def _evict_over_cap(self, *, protect=None) -> None:
        cap = getattr(config, "STATE_MAX_PANES", 256)
        n = len(self._panes)
        if n <= cap:
            return
        # oldest-first by last-change time; never evict the pane we just touched.
        victims = sorted(self._panes.items(), key=lambda kv: kv[1].get("last_change_ts", 0))
        for vkey, _ in victims:
            if n <= cap:
                break
            if vkey == protect:
                continue
            del self._panes[vkey]
            n -= 1

    def prune(self, live_keys) -> int:
        """Drop tracked records for panes that are no longer live (e.g. closed/exited).

        Called with the CURRENT set of pane keys each poll so `_panes` reflects only
        existing panes instead of accumulating a record for every pane ever seen.
        Returns the number of stale records evicted.
        """
        live = {str(k) for k in (live_keys or [])}
        stale = [k for k in self._panes if k not in live]
        for k in stale:
            self._panes.pop(k, None)
        return len(stale)

    def state_since(self, target):
        """Epoch-seconds `now` at which the pane's CURRENT state began, or None if unseen.

        `seconds-in-state = now - state_since(target)` — drives the "working 2m13s" label.
        """
        rec = self._panes.get(str(target))
        if rec is None:
            return None
        return rec.get("state_since")

    def finished_at(self, target):
        """Epoch-seconds when the pane last LEFT processing (a turn finished), or None if
        it hasn't finished one since first seen. Stable across IDLE<->WAITING flicker."""
        rec = self._panes.get(str(target))
        if rec is None:
            return None
        return rec.get("finished_at")

    def current_state(self, target, now: float | None = None) -> dict:
        """Read the cached per-pane state without capturing or advancing the state machine."""
        rec = self._panes.get(str(target))
        if rec is None:
            return {
                "state": "",
                "visual_state": None,
                "visual_reason": None,
                "dead": False,
                "since_s": None,
                "finished_s": None,
                "visual_since_s": None,
            }
        if now is None:
            now = time.time()

        def _elapsed(ts):
            if ts is None:
                return None
            try:
                return max(0, int(float(now) - float(ts)))
            except (TypeError, ValueError):
                return None

        return {
            "state": rec.get("state") or "",
            "visual_state": rec.get("visual_state"),
            "visual_reason": rec.get("visual_reason"),
            "dead": bool(rec.get("dead")),
            "since_s": _elapsed(rec.get("state_since")),
            "finished_s": _elapsed(rec.get("finished_at")),
            "visual_since_s": _elapsed(rec.get("visual_since")),
        }

    def visual_state(self, target):
        rec = self._panes.get(str(target))
        return rec.get("visual_state") if rec else None

    def visual_since(self, target):
        rec = self._panes.get(str(target))
        return rec.get("visual_since") if rec else None

    def visual_reason(self, target):
        rec = self._panes.get(str(target))
        return rec.get("visual_reason") if rec else None

    def visual_history(self, target):
        rec = self._panes.get(str(target))
        return list(rec.get("visual_history") or []) if rec else []

    def history(self, target):
        """The capped list of recent `{state, ts}` transitions for a pane ([] if unseen)."""
        rec = self._panes.get(str(target))
        if rec is None:
            return []
        return list(rec.get("history") or [])
