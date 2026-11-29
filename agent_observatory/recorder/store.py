"""recorder/store.py — the ONLY filesystem writer for the pane recorder.

The observatory polls a rendered capture of every live pane each cycle. This module turns
those captures into durable per-pane transcripts on disk: it appends only the genuinely
NEW tail of each frame (delta, via observatory.session_store._delta — a repaint adds
nothing), remembers what was started in which pane, and SEALS a recording into history
when its pane closes. The agent's own JSONL becomes optional enrichment (R7), never a
dependency (SPEC_PANE_RECORDER.md §1).

Why this lives in `recorder/` (a sibling of the read-only observatory/ package): the
startup AST self-check forbids observatory/ + app.py from performing ANY filesystem
mutation. So every write — atomic meta (tempfile + os.replace), append-only logs, retention
deletes, registry rotation — is confined HERE, exactly as crew/manifest.py confines the
crew writes (the compensating guard: every path is resolved and asserted under RECORDER_DIR).

State model (§6):
  RECORDER_DIR/
    registry.jsonl[.1]   append-only event trail, rotated ONCE at REGISTRY_MAX_BYTES
    open/<sid>.log       plain UTF-8 rendered lines, append-only, hard-capped
    open/<sid>.meta.json atomic-rewritten on every update
    closed/<sid>.{log,meta.json}   sealed (os.replace from open/), retention-gated

The in-RAM `open_index` (a module-level singleton) holds, per open sid: the meta dict,
prev_frame (the last capture tail we diffed against), and absent_count (the N3 seal
debounce). absent_count is RAM-ONLY — it is NEVER written to meta.json and resets to 0 on
warm re-registration (F-B: a pre-crash count must not seal a pane that came back).

An explicit observatory close stamps ``close_requested_at`` before the PTY kill.  A pane
which instead reports ``dead`` or disappears for two trusted polls is sealed as ``crashed``;
its bounded recorder tail and exit context ride in the closed metadata so the archive can
show the cause without asking an operator to discover a file under ``pane_logs``.

EVERY phase of sync() is individually guarded so sync() NEVER raises (R2); the app.py call
site wraps it again. Stdlib only (R11).
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Optional

from observatory import config
from observatory.session_store import _delta   # IMPORT only — never copied/modified
from . import probe as _probe                  # the PROBE fingerprint (pure; safety boundary)
from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)

# --- de-noise for the open live log -----------------------------------------
# The open/ log feeds the Cli_loop_Engine (error/limit detection), so it should be clean recent
# output, not the raw repaint scrape. Drop braille-only spinner frames and terminal query-response
# remnants ("[?1;2c", "11;rgb:…") that ptyd's strip leaves; collapse blank runs and consecutive
# repeats. Real content (errors, tool output, prose) is kept verbatim.
_REC_SPINNER_RE = re.compile(r"^[⠀-⣿\s]+$")
# Match ONLY genuine ESC-stripped CSI/OSC remnants — a private/DA reply ("[?1;2c"), a numeric CSI
# ("[2004h", "[38;5;1m") or an OSC colour reply ("11;rgb:…"). Crucially NOT a bare "[" + letter, so
# real text like "[API Error: 403 …]" (the limit message the engine needs) is preserved.
_REC_ANSI_REMNANT_RE = re.compile(
    r"\[\?[\d;]*[A-Za-z]"           # [?1;2c  (private mode / DA response)
    r"|\[\d[\d;]*[A-Za-z]"          # [2004h , [38;5;1m  (numeric CSI)
    r"|\d{1,3};rgb:[0-9a-fA-F/]+"   # 11;rgb:0b0b/0e0e/1414  (OSC colour reply)
)


# A terminal row is at most a few hundred columns. Anything far longer is not a line — it is a
# repaint that lost its boundaries (see _split_overlong). 2000 leaves generous headroom over any real
# terminal width while still bounding the damage.
_REC_MAX_LINE_CHARS = 2000


def _cr_overwrite(s: str) -> str:
    """Apply carriage-return OVERWRITE semantics instead of deleting the \\r.

    ``"loading 10%\\rloading 90%\\rdone"`` is three successive repaints of ONE terminal row; what the
    row actually shows is ``"done"``. The old code did ``.replace("\\r", "")``, which CONCATENATED
    every revision into one mega-line — a spinner or progress bar could grow a single "line" to tens
    of kilobytes, and the loop engine, reading that as one line, could never tell where a banner
    started or ended (the malformed transcript this fix exists for).
    """
    if "\r" not in s:
        return s
    # Keep the last non-empty segment: that is what remains on the row after the final overwrite.
    segments = [seg for seg in s.split("\r") if seg.strip()]
    return segments[-1] if segments else ""


def _split_overlong(s: str, limit: int = _REC_MAX_LINE_CHARS):
    """Yield ``s`` in <= ``limit``-char pieces so ONE collapsed repaint can never become one row.

    A full-screen redraw emits ``ESC[<row>;<col>H`` + text with no newlines; ptyd's ANSI strip deletes
    the cursor moves and leaves a single \\n-free run, which the frame splitter then treats as one
    line. Preserving *some* boundary is what lets a line-scoped rule match ("structure not token") and
    what stops a `.*` from bridging the whole screen.
    """
    if len(s) <= limit:
        return [s]
    return [s[i:i + limit] for i in range(0, len(s), limit)]


def _denoise(lines) -> list:
    """De-noise a frame's lines, PRESERVING TERMINAL LINE BOUNDARIES.

    Each incoming element is first resolved into real rows (CR overwrite applied, an oversized
    boundary-less repaint chopped) and only then de-noised, so one repaint can never arrive
    downstream as a single kilobyte-long "line".
    """
    out: list = []
    blanks = 0
    for raw_ln in lines:
        pieces = _split_overlong(_cr_overwrite(str(raw_ln)))
        for n, ln in enumerate(pieces):
            s = _REC_ANSI_REMNANT_RE.sub("", ln.rstrip())
            if _REC_SPINNER_RE.match(s):          # braille-only spinner animation frame
                continue
            if not s.strip():                     # collapse blank runs to a single blank
                blanks += 1
                if blanks > 1:
                    continue
                out.append("")
                continue
            blanks = 0
            # Collapse a consecutive repaint repeat — but NEVER between pieces of the SAME source
            # line: two chunks of one long repaint can legitimately be identical, and dropping one
            # would silently delete screen content rather than de-noise it.
            if n == 0 and out and out[-1] == s:
                continue
            out.append(s)
    return out


def _roll_open_log(path: Path, lines) -> int:
    """Append de-noised lines to the open log, then trim it to the rolling tail (last N lines, also
    bounded by bytes). open/ is a recent-output buffer; the full record is chat_history + closed/."""
    clean = _denoise(lines)
    if not clean:
        return 0
    written = _append_lines(path, clean)
    try:
        if path.stat().st_size <= config.RECORDER_OPEN_TAIL_BYTES:
            return written
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = data[-config.RECORDER_OPEN_TAIL_LINES:]
        # also enforce the byte bound from the tail end (keep the most recent lines that fit)
        max_bytes = config.RECORDER_OPEN_TAIL_BYTES
        acc, kept = 0, []
        for ln in reversed(tail):
            raw = ln.encode("utf-8")
            b = len(raw) + 1
            if acc + b > max_bytes:
                if kept:
                    break
                budget = max_bytes - 1
                if budget > 0:
                    kept.append(raw[-budget:].decode("utf-8", errors="ignore"))
                break
            else:
                kept.append(ln)
                acc += b
        kept.reverse()
        tmp = path.with_suffix(".log.roll.tmp")
        payload = ("\n".join(kept) + "\n") if kept else ""
        tmp.write_text(payload, encoding="utf-8")
        _atomic.replace(tmp, path)
    except OSError:
        pass
    return written

log = logging.getLogger("recorder.store")

# --- in-RAM open index (module-level singleton) ------------------------------
# sid -> {"meta": dict, "prev_frame": str, "absent_count": int}.
# Rebuilt lazily from disk on warm restart (the open/<sid>.meta.json files are the truth;
# this dict only adds the RAM-only prev_frame + absent_count). The first sync after a (re)start
# adopts any pre-existing open/ recordings into this dict (see _reconcile_open_dir) so the seal
# phase can retire the ones whose pane is no longer live — without it, a pane that was open when the
# recorder restarted becomes a permanent orphan in open/ (never sealed).
_open_index: dict = {}
# sid -> terminal state for a recording sealed by this process.  ptyd deliberately retains a
# dead row for a short grace period; without this memo every poll would register and crash-seal
# that same immutable row again.  The closed meta is the restart backstop, and a positively alive
# row clears the memo (unit fixtures may recycle ids even though production ptyd never does).
_finalized_ids: dict[str, str] = {}
_boot_reconciled: bool = False
# Monotonic-ish (wall-clock `now` passed in) timestamp of the last retention sweep
# (retention runs at most once/hour).
_last_retention: float = 0.0
# Re-entrancy guard (blind-audit P2): _poll_once is driven by TWO loops (the 10s poller
# and the 2s mtime-net), both funnel into sync() via to_thread workers — overlapping
# passes would interleave mutations of the RAM singletons above. Non-blocking: an
# overlapping pass SKIPS (its data re-arrives with the next tick) rather than queueing.
_SYNC_LOCK = threading.Lock()

# Metadata carries only a diagnostic tail, never the recorder's full rolling buffer.  Fixed here
# rather than exposed as another operator setting: 80 lines / 8 KiB covers the measured 32-line
# Kimi EMFILE trace while keeping a many-row /api/recordings payload bounded.
_CRASH_TAIL_LINES = 80
_CRASH_TAIL_CHARS = 8 * 1024


class _Unchanged:
    """The ``UNCHANGED`` capture marker's type (a named singleton, so logs and reprs say what it is)."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "recorder.UNCHANGED"


#: A capture value meaning "this pane emitted nothing since the frame the recorder already holds"
#: (the poller's history-pass activity gate, capacity card 2026-11-20_0001). ``sync`` treats it
#: EXACTLY like being handed that same frame again — which yields no delta and keeps
#: ``prev_frame`` — without the caller having to fetch and keep a multi-MB capture to prove it.
#: A pane the recorder holds no frame for is skipped for that pass; the gate never sends the
#: marker for one (see :func:`holds_frame`).
UNCHANGED = _Unchanged()


#: sids whose most recent ingest raised: their held frame may be behind the last capture, so
#: ``holds_frame`` says no and the gate captures again (the retry the old every-pass capture gave).
_ingest_failed: set = set()


def holds_frame(sid: str) -> bool:
    """True when the recorder has an open frame for ``sid`` that ``UNCHANGED`` can stand for:
    the pane is open-indexed and its last ingest succeeded."""
    return sid in _open_index and sid not in _ingest_failed


# --- path helpers (every path asserted under RECORDER_DIR) -------------------

def _root() -> Path:
    return Path(config.RECORDER_DIR)


def _safe(*parts: str) -> Path:
    """A path under RECORDER_DIR, asserted contained (no `..`/absolute escape).

    A ptyd session id is a UUID, but we never trust it blindly — the same compensating
    guard crew/manifest.py uses for being outside the AST self-check.
    """
    base = _root().resolve()
    p = base.joinpath(*[str(x) for x in parts]).resolve()
    p.relative_to(base)   # raises ValueError if it escapes the root
    return p


def _open_dir() -> Path:
    return _safe("open")


def _closed_dir() -> Path:
    return _safe("closed")


def _log_path(sid: str, *, closed: bool = False) -> Path:
    return _safe("closed" if closed else "open", f"{sid}.log")


def _meta_path(sid: str, *, closed: bool = False) -> Path:
    return _safe("closed" if closed else "open", f"{sid}.meta.json")


def _registry_path() -> Path:
    return _safe("registry.jsonl")


def _ensure_dirs() -> None:
    """Create RECORDER_DIR/open + closed lazily. Called only on a real write path, so
    RECORDER_ENABLED=0 (which never reaches a writer) creates NOTHING (the kill-switch)."""
    _open_dir().mkdir(parents=True, exist_ok=True)
    _closed_dir().mkdir(parents=True, exist_ok=True)


# --- atomic / append primitives ----------------------------------------------

def _atomic_write_json(path: Path, data: dict) -> None:
    """Atomically write `data` as JSON (tempfile in the same dir + os.replace) (R6).

    Same-dir temp guarantees os.replace is a rename, not a cross-device copy. The fd is
    fsync'd before replace so a crash can't leave a half-written meta as the live file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic.replace(tmp, path)
    except BaseException:
        # leave nothing behind on failure
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


# --- Hermes transcript persistence ------------------------------------------------------------
# Hermes has no durable JSONL transcript, so the dashboard parses its terminal and caches the
# result in RAM — which is lost on an obs restart (an idle Hermes pane then goes blank). app.py
# is barred from writing the filesystem (startup self-check), so it persists through HERE, the
# sanctioned writer: one small JSON per pane+tab under RECORDER_DIR/hermes/, keyed by the stable
# pane address. Best-effort + atomic; a no-op when the recorder kill-switch is off.
def _hermes_safe(s: str) -> str:
    return "".join(c if (c.isalnum() or c in "_.-") else "_" for c in str(s)) or "_"


def _hermes_transcript_path(addr: str, include_tools: bool, session: str = "") -> Path:
    # The SESSION (pid+start-time) is in the FILENAME, not just inside the JSON: each pane session
    # gets its OWN file, so a recycled pane address can never even transiently serve a dead pane's
    # transcript (no two sessions share a file to clobber). One file per pane-session + tab.
    return _safe("hermes",
                 f"{_hermes_safe(addr)}.{_hermes_safe(session)}.{'all' if include_tools else 'conv'}.json")


def save_hermes_transcript(addr: str, include_tools: bool, lines, ts: float,
                           session: str = "") -> None:
    if not config.RECORDER_ENABLED:
        return
    try:
        p = _hermes_transcript_path(addr, include_tools, session)
        _atomic_write_json(p, {"lines": list(lines or []), "ts": float(ts),
                               "session": str(session or "")})
        # GC: drop any OTHER-session files for this addr+tab (leftovers from a recycled address).
        suffix = f".{'all' if include_tools else 'conv'}.json"
        for old in p.parent.glob(f"{_hermes_safe(addr)}.*{suffix}"):
            if old != p:
                old.unlink(missing_ok=True)
    except Exception:  # persistence must never break the response
        pass


def load_hermes_transcript(addr: str, include_tools: bool, session: str = "") -> Optional[dict]:
    """Return this pane-session's persisted transcript {'lines':[...], 'ts':float} or None."""
    try:
        return _read_json(_hermes_transcript_path(addr, include_tools, session))
    except Exception:
        return None


def _append_lines(path: Path, lines) -> int:
    r"""Append rendered lines (each as its own '\n'-terminated row). Returns bytes written.
    Append-only (mode 'a') — the recorder never rewrites a log; only retention deletes it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join((ln if ln.endswith("\n") else ln + "\n") for ln in lines)
    if not payload:
        return 0
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(payload)
    return len(payload.encode("utf-8"))


def _append_registry(row: dict) -> None:
    """Append one event row to registry.jsonl (append-only; rotated by retention)."""
    line = json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
    path = _registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)


def _bytes(lines) -> int:
    return sum(len((ln + "\n").encode("utf-8")) for ln in lines)


def _frame_tail(cap: str) -> str:
    """The last RECORDER_FRAME_TAIL_LINES of a capture — the frame-size bound (S4/§8).

    Trailing BLANK lines are stripped first: they are render padding / trailing-newline
    artifacts with no content, and a trailing '' on prev vs a content line on cur breaks
    `_delta`'s suffix/prefix overlap entirely — the WHOLE frame then re-appends on every
    pass (duplication bloat; caught by main-agent semantic validation 2026-06-12).
    Interior blank lines are preserved."""
    if not cap:
        return ""
    parts = cap.split("\n")
    while parts and not parts[-1].strip():
        parts.pop()
    n = config.RECORDER_FRAME_TAIL_LINES
    if len(parts) > n:
        parts = parts[-n:]
    return "\n".join(parts)


def frame_tail(cap) -> str:
    """Public form of :func:`_frame_tail` for the history pass (capacity card 2): it hands the
    recorder only this tail. Idempotent — the tail of a tail is itself — so ``_ingest_one``'s own
    ``_frame_tail`` of it returns the same frame. ``UNCHANGED`` and non-strings pass through."""
    if not isinstance(cap, str):
        return cap
    return _frame_tail(cap)


def infer_crew_id(cwd: Optional[str]) -> Optional[str]:
    """Derive a crew_id from a pane cwd via the worktree convention (S10):
    <repo>/<CREW_WORKTREE_SUBDIR>/<crew_id>[/...]. None for non-crew / arena panes."""
    if not cwd:
        return None
    sub = config.CREW_WORKTREE_SUBDIR
    parts = Path(str(cwd)).parts
    try:
        i = parts.index(sub)
    except ValueError:
        return None
    if i + 1 < len(parts):
        return parts[i + 1]
    return None


# --- ingest phase ------------------------------------------------------------

_RESTART_MARKER = "--- recorder restarted (obs process) ---"
_TRUNCATE_MARKER = "--- recording truncated: pane exceeded {mb} MB cap ---"


def _register_cold(sid: str, pane: dict, now: float) -> dict:
    """First-ever sight of a pane: write a fresh meta + a registry 'seen' row. prev_frame=""."""
    cwd = pane.get("cwd")
    meta = {
        "sid": sid,
        "label": pane.get("session") or pane.get("command") or pane.get("label") or sid,
        "kind": pane.get("agent_kind") or pane.get("command") or "",
        "cwd": cwd or "",
        "crew_id": infer_crew_id(cwd),
        "started_at": pane.get("created_at") or "",
        # The chat-history identity link (pane_id|pid:<pid>|start:<started_at>): lets the
        # /recordings page resolve this pane's send-box-driven chat AFTER the pane has closed
        # (the durable pane registry outlives the ptyd session). None when ptyd gave no pid —
        # the recording then degrades to the raw-replay view (never an error).
        "pid": pane.get("pid"),
        "first_seen": now,
        "truncated": False,
    }
    _atomic_write_json(_meta_path(sid), meta)
    _append_registry({"ev": "seen", "sid": sid, "ts": now, "label": meta["label"],
                      "kind": meta["kind"], "cwd": meta["cwd"], "crew_id": meta["crew_id"],
                      "started_at": meta["started_at"]})
    _open_index[sid] = {"meta": meta, "prev_frame": "", "absent_count": 0}
    return meta


def _register_warm(sid: str, cap_tail: str, now: float) -> Optional[dict]:
    """Warm restart: an open/<sid>.log already exists (obs restarted, pane still live).
    Register from the existing meta, seed prev_frame from the CURRENT tail (NO backfill of
    the lines we missed while down), and append ONE marker line (§7a / edge case)."""
    meta = _read_json(_meta_path(sid))
    if meta is None:
        # log exists but meta lost/corrupt — rebuild a minimal meta so we don't lose the log.
        meta = {"sid": sid, "label": sid, "kind": "", "cwd": "", "crew_id": None,
                "started_at": "", "first_seen": now, "truncated": False}
        _atomic_write_json(_meta_path(sid), meta)
    # F-B: absent_count is RAM-only and resets to 0 here — a pre-crash count must not seal a
    # pane that came back. prev_frame = the current tail => NO backfill of the missed window.
    _open_index[sid] = {"meta": meta, "prev_frame": cap_tail, "absent_count": 0}
    if not meta.get("truncated"):
        _append_lines(_log_path(sid), [_RESTART_MARKER])
    _append_registry({"ev": "restarted", "sid": sid, "ts": now,
                      "label": meta.get("label"), "kind": meta.get("kind"),
                      "cwd": meta.get("cwd"), "crew_id": meta.get("crew_id"),
                      "started_at": meta.get("started_at")})
    return meta


def _ingest_one(sid: str, pane: dict, cap: str, now: float) -> None:
    """Ingest one pane's capture (individually guarded by the caller's per-pane try/except).

    Cold registration / warm-restart resume / delta-append / first-frame cap / 64MB cap.
    """
    cap_tail = _frame_tail(cap)
    entry = _open_index.get(sid)
    first_frame = False
    if entry is None:
        if _log_path(sid).exists():
            _register_warm(sid, cap_tail, now)
            entry = _open_index.get(sid)
        else:
            _register_cold(sid, pane, now)
            entry = _open_index.get(sid)
            first_frame = True
    if entry is None:   # registration failed defensively — nothing more to do this pass
        return
    meta = entry["meta"]
    prev = entry["prev_frame"]
    # Heal the chat identity link ONCE for a recording registered before pid was stamped (or a
    # warm-restarted meta that never had it): one atomic meta rewrite, then the flag persists.
    # Without it the /recordings page of the future CLOSED pane could never resolve its chat.
    if not meta.get("pid") and pane.get("pid"):
        meta["pid"] = pane.get("pid")
        try:
            _atomic_write_json(_meta_path(sid), meta)
        except Exception:   # a heal hiccup only costs the link — never the recording
            pass
    # Cheap short-circuit (§8 N5): an identical frame yields no delta — skip the O(k^2) scan.
    if cap_tail != prev:
        delta = _delta(prev, cap_tail)
    else:
        delta = []
    if first_frame and delta:
        # cold-registration backfill cap: keep only the last N lines of the very first frame.
        delta = delta[-config.RECORDER_FIRST_FRAME_MAX_LINES:]
    if delta:
        # De-noise + roll: open/<sid>.log is a clean, bounded recent-output buffer (the full record
        # is chat_history + the sealed closed/ tail), so there is no hard truncate/stop anymore —
        # the rolling tail keeps it small forever. prev_frame stays the RAW cap_tail so _delta is
        # unaffected; only what we WRITE is de-noised.
        _roll_open_log(_log_path(sid), delta)
    entry["prev_frame"] = cap_tail
    entry["absent_count"] = 0


def _ingest_unchanged(sid: str, pane: dict) -> None:
    """``_ingest_one`` for a capture identical to the held frame, without the capture.

    An identical frame takes ``_ingest_one``'s short-circuit (no delta, nothing appended) and then
    only re-stores ``prev_frame`` (the same value) and zeroes ``absent_count``; the pid heal above
    it is the one other step that can act, so it runs here too. Nothing else is touched."""
    entry = _open_index.get(sid)
    if entry is None:       # no frame to stand for: nothing to do this pass (the gate never sends it)
        return
    meta = entry["meta"]
    if not meta.get("pid") and pane.get("pid"):
        meta["pid"] = pane.get("pid")
        try:
            _atomic_write_json(_meta_path(sid), meta)
        except Exception:   # a heal hiccup only costs the link — never the recording
            pass
    entry["absent_count"] = 0


# --- seal phase --------------------------------------------------------------

def _prepare_close_unlocked(sid: str, pane: dict, now: float) -> bool:
    """Ensure an open row exists and durably mark the operator's explicit close intent."""
    if sid in _finalized_ids:
        return False
    found = _locate_meta(sid)
    if found is not None and found[1]:
        _finalized_ids[sid] = str(found[0].get("state") or "closed")
        return False
    entry = _open_index.get(sid)
    if entry is None:
        meta = _read_json(_meta_path(sid))
        if meta is not None or _log_path(sid).exists():
            meta = meta or {
                "sid": sid, "label": sid, "kind": "", "cwd": "", "crew_id": None,
                "started_at": "", "first_seen": now, "truncated": False,
            }
            entry = {"meta": meta, "prev_frame": "", "absent_count": 0}
            _open_index[sid] = entry
        else:
            _register_cold(sid, pane or {"pane_id": sid}, now)
            entry = _open_index.get(sid)
    if entry is None:
        return False
    meta = entry["meta"]
    meta["close_requested_at"] = now
    _atomic_write_json(_meta_path(sid), meta)
    return True


def mark_close_requested(sid: str, pane: dict, now: float) -> bool:
    """Persist the clean-close intent before the destructive ptyd call.

    This is the race fence between the HTTP close worker and the recorder poller: if the
    process vanishes between kill and finalization, the ordinary seal path still reads the
    marker and reports ``closed`` rather than ``crashed``.
    """
    if not config.RECORDER_ENABLED:
        return False
    sid = str(sid or "").strip()
    if not sid:
        return False
    with _SYNC_LOCK:
        try:
            _ensure_dirs()
            return _prepare_close_unlocked(sid, pane, float(now))
        except Exception as exc:  # noqa: BLE001 — recording failure never blocks a pane close
            log.warning("recorder: could not mark close request for %s (%s)", sid, exc)
            return False


def cancel_close_requested(sid: str) -> None:
    """Remove a pending clean-close marker when ptyd refused the requested kill."""
    if not config.RECORDER_ENABLED:
        return
    sid = str(sid or "").strip()
    if not sid:
        return
    with _SYNC_LOCK:
        try:
            entry = _open_index.get(sid)
            meta = (entry or {}).get("meta") or _read_json(_meta_path(sid))
            if not isinstance(meta, dict) or "close_requested_at" not in meta:
                return
            meta.pop("close_requested_at", None)
            if entry is not None:
                entry["meta"] = meta
            _atomic_write_json(_meta_path(sid), meta)
        except Exception as exc:  # noqa: BLE001
            log.warning("recorder: could not clear close request for %s (%s)", sid, exc)


def finalize_explicit_close(sid: str, pane: dict, now: float) -> bool:
    """Seal one successful observatory close immediately as ``closed`` (never ``crashed``)."""
    if not config.RECORDER_ENABLED:
        return False
    sid = str(sid or "").strip()
    if not sid:
        return False
    with _SYNC_LOCK:
        try:
            _ensure_dirs()
            if sid in _finalized_ids:
                return _finalized_ids[sid] == "closed"
            if not _prepare_close_unlocked(sid, pane, float(now)):
                return False
            seal(sid, float(now), state="closed")
            return True
        except Exception as exc:  # noqa: BLE001 — the pane is already closed; keep that truth
            log.warning("recorder: clean-close finalization failed for %s (%s)", sid, exc)
            return False


def finalize_owner_close(sid: str, now: float) -> bool:
    """Seal a recording as ``closed`` after the pane's OWNER force-killed it (the train engine's
    targeted close, which never goes through the operator's close button, so without this the
    pane simply vanishes and reads as a crash).

    Only a recording that already exists: an owner also closes scratch panes no poll ever saw,
    and those must not become empty rows. The owner may be a different process from the poller,
    whose RAM index still holds the pane — see ``_sealed_by_another_process``."""
    sid = str(sid or "").strip()
    found = _locate_meta(sid) if sid else None
    if found is None or found[1]:
        return False
    return finalize_explicit_close(sid, {}, now)


def _bounded_crash_tail(path: Path) -> list[str]:
    """The last useful recorder lines, bounded for durable metadata and API payloads."""
    lines = _read_log_lines(path) or []
    tail = [str(line) for line in lines[-_CRASH_TAIL_LINES:]]
    if tail and len(tail[-1]) + 1 > _CRASH_TAIL_CHARS:
        tail[-1] = tail[-1][-(_CRASH_TAIL_CHARS - 1):]
    while len(tail) > 1 and sum(len(line) + 1 for line in tail) > _CRASH_TAIL_CHARS:
        tail.pop(0)
    return tail


def _exit_context(row: Optional[dict], *, reason: str) -> dict:
    row = row or {}
    return {
        "reason": str(reason or "unexpected_process_exit"),
        "exit_code": row.get("exit_code"),
        "pid": row.get("pid"),
    }


def seal(sid: str, now: float, *, state: Optional[str] = None,
         exit_context: Optional[dict] = None) -> None:
    """Move open/<sid>.{log,meta.json} -> closed/ and stamp its terminal state.

    Name collision in closed/ (a re-used sid that closed before) -> '-2', '-3'… suffix; we
    NEVER overwrite a prior closed recording (§10 / R6).

    ``state`` is ``closed`` only for the observatory's explicit close door.  Every other
    positively observed terminal edge is an unexpected exit and therefore ``crashed``.
    """
    entry = _open_index.pop(sid, None)
    meta = (entry or {}).get("meta") or _read_json(_meta_path(sid)) or {"sid": sid}
    meta["closed_at"] = now
    terminal_state = str(state or ("closed" if meta.get("close_requested_at") else "crashed"))
    if terminal_state not in ("closed", "crashed"):
        terminal_state = "crashed"
    meta["state"] = terminal_state
    if terminal_state == "crashed":
        meta["crashed_at"] = now
        context = dict(exit_context or _exit_context(
            None, reason="session_missing_between_polls"))
        # A vanished row cannot report its final exit code, but the recorder already knows the
        # process identity from the last live poll.  Keep that useful context instead of replacing
        # it with null merely because ptyd no longer has a row to supply.
        if context.get("pid") is None and meta.get("pid") is not None:
            context["pid"] = meta.get("pid")
        meta["exit_context"] = context
    else:
        meta.pop("crashed_at", None)
        meta.pop("exit_context", None)
        meta.pop("crash_tail", None)
        meta.pop("recorder_tail_pointer", None)
    # PROBE flag, stamped ONCE at the open->closed transition: the pane's identity (kind/label/cwd)
    # is final here, and the retention sweep then reads a decided flag instead of re-deciding on
    # every hourly pass. A meta sealed before this shipped simply has no field — `probe.probe_flag`
    # computes the same answer on read (see `list_recordings`), so nothing is ever migrated.
    meta["probe"] = _probe.is_probe_meta(meta)
    _closed_dir().mkdir(parents=True, exist_ok=True)
    base = sid
    n = 1
    while _meta_path(base, closed=True).exists() or _log_path(base, closed=True).exists():
        n += 1
        base = f"{sid}-{n}"
    src_log = _log_path(sid)
    if terminal_state == "crashed":
        meta["crash_tail"] = _bounded_crash_tail(src_log)
        meta["recorder_tail_pointer"] = f"closed/{base}.log"
    # write the (updated) meta into closed/ first, then move the log over it.
    _atomic_write_json(_meta_path(base, closed=True), meta)
    if src_log.exists():
        _atomic.replace(src_log, _log_path(base, closed=True))
    # drop the now-stale open/ meta (its content is already in closed/).
    try:
        os.unlink(_meta_path(sid))
    except OSError:
        pass
    _append_registry({"ev": "sealed", "sid": sid, "ts": now, "label": meta.get("label"),
                      "kind": meta.get("kind"), "cwd": meta.get("cwd"),
                      "crew_id": meta.get("crew_id"), "started_at": meta.get("started_at"),
                      "state": terminal_state})
    _finalized_ids[sid] = terminal_state
    if terminal_state == "crashed":
        context = meta.get("exit_context") or {}
        log.warning(
            "PANE CRASHED session %s: reason=%s pid=%s exit_code=%s recorder_tail=%s",
            sid, context.get("reason"), context.get("pid"), context.get("exit_code"),
            meta.get("recorder_tail_pointer"),
        )


def _reconcile_open_dir() -> None:
    """One-time (first sync after a (re)start): adopt every recording already sitting in open/ into
    the RAM index, so the seal phase retires the ones whose pane is no longer live.

    _open_index is RAM-only and otherwise only learns panes it watches go live since boot, so a pane
    that was open when the recorder/obs/ptyd restarted is invisible to the seal phase and lingers in
    open/ forever. Adopting the on-disk open/ entries here (the meta files are the truth) lets the
    normal two-sync debounce seal the dead ones to closed/. Idempotent + fully guarded."""
    global _boot_reconciled
    if _boot_reconciled:
        return
    _boot_reconciled = True
    try:
        sids = set()
        for p in _open_dir().iterdir():
            if p.name.endswith(".meta.json"):
                sids.add(p.name[: -len(".meta.json")])
            elif p.name.endswith(".log"):
                sids.add(p.name[: -len(".log")])
    except OSError:
        return
    for sid in sids:
        if sid in _open_index:
            continue
        meta = _read_json(_meta_path(sid)) or {"sid": sid}
        _open_index[sid] = {"meta": meta, "prev_frame": "", "absent_count": 0}


def _sealed_by_another_process(sid: str, entry: dict) -> bool:
    """True (and the stale RAM entry dropped) when this very recording was already sealed from
    another process, e.g. a train engine run from the shell. Sealing it again here would add a
    false ``crashed`` row. A reused sid has a different ``first_seen`` and keeps its own row."""
    sealed = _read_json(_meta_path(sid, closed=True))
    if sealed is None or sealed.get("first_seen") != (entry.get("meta") or {}).get("first_seen"):
        return False
    _open_index.pop(sid, None)
    _finalized_ids[sid] = str(sealed.get("state") or "closed")
    return True


def _seal_requested_close(sid: str, requested_at: float, now: float) -> None:
    """Seal a pane ptyd reports a client asked to end (``DELETE /sessions/{id}``) as closed.

    The observatory's own close door is not the only one: a tool that holds no observatory
    import (the Gamecraft Foundry's auto-closer, a script, Space Hub's fallback) closes through
    ptyd directly, and before ptyd remembered those closes every one of them read CRASHED.
    ``close_via`` records which door it was; a close the observatory had already marked keeps
    its own ``close_requested_at``."""
    entry = _open_index.get(sid)
    if entry is not None:
        meta = entry.get("meta") or {"sid": sid}
        meta.setdefault("close_requested_at", float(requested_at))
        meta.setdefault("close_via", "ptyd")
        entry["meta"] = meta
    seal(sid, now, state="closed")


def _seal_phase(live_ids: set, dead_rows: dict, now: float,
                closed_on_request: Optional[dict] = None) -> None:
    """Seal positively dead panes now; debounce sessions which vanished between polls.

    One absent sync (a momentary /sessions blip or the boot resume race) only increments
    the RAM-only absent_count; a pane that truly vanished seals one pass (~poll interval)
    later.  A ptyd row carrying ``alive:false`` is direct process-exit evidence and needs no
    absence debounce.  boot_reconcile IS this same path — no special first-pass sweep needed.

    ``closed_on_request`` (ptyd's ``{id: requested_at}``) is positive evidence too: a pane a
    client asked ptyd to end seals CLOSED at once, whether its row is retained dead or gone.
    """
    requested = closed_on_request or {}
    for sid, row in dead_rows.items():
        if sid not in _open_index:
            continue
        asked = row.get("close_requested_at") or requested.get(sid)
        if asked:
            _seal_requested_close(sid, asked, now)
            continue
        seal(sid, now, state="crashed", exit_context=_exit_context(
            row, reason="process_exited_without_close_request"))
    for sid in list(_open_index.keys()):
        if sid in live_ids:
            continue
        entry = _open_index.get(sid)
        if entry is None:
            continue
        if sid in requested:
            if not _sealed_by_another_process(sid, entry):
                _seal_requested_close(sid, requested[sid], now)
            continue
        entry["absent_count"] = entry.get("absent_count", 0) + 1
        if entry["absent_count"] >= 2:
            if _sealed_by_another_process(sid, entry):
                continue
            seal(sid, now, exit_context=_exit_context(
                None, reason="session_missing_between_polls"))


# --- retention phase ---------------------------------------------------------

def _dir_size(d: Path) -> int:
    """Total bytes of files directly under d (open/ and closed/ are flat). Best-effort."""
    total = 0
    try:
        for p in d.iterdir():
            try:
                if p.is_file():
                    total += p.stat().st_size
                elif p.is_dir():
                    total += _dir_size(p)
            except OSError:
                continue
    except OSError:
        return 0
    return total


def _closed_metas_oldest_first() -> list:
    """[(closed_at, sid_base, meta)] for every closed recording, oldest first. closed_at falls
    back to the meta file mtime if the field is missing; ``meta`` is ``{}`` when it is unreadable.

    The meta rides along because the retention phase now needs more than the stamp: the
    probe-purge asks each survivor whether it is a test artefact, and re-reading every meta a
    second time for that would double the sweep's I/O."""
    out = []
    cdir = _closed_dir()
    try:
        metas = [p for p in cdir.iterdir() if p.name.endswith(".meta.json")]
    except OSError:
        return out
    for mp in metas:
        base = mp.name[: -len(".meta.json")]
        meta = _read_json(mp)
        ts = (meta or {}).get("closed_at")
        if ts is None:
            try:
                ts = mp.stat().st_mtime
            except OSError:
                ts = 0.0
        out.append((float(ts), base, meta or {}))
    out.sort(key=lambda x: x[0])
    return out


def _delete_closed(base: str, now: float) -> None:
    for closed in (_log_path(base, closed=True), _meta_path(base, closed=True)):
        try:
            os.unlink(closed)
        except OSError:
            pass
    _append_registry({"ev": "purged", "sid": base, "ts": now})


def _rotate_registry(now: float) -> None:
    """Rotate registry.jsonl -> registry.jsonl.1 once at the cap (overwrite prior .1).
    Bounds the trail at ~16MB forever (§6)."""
    reg = _registry_path()
    try:
        if reg.exists() and reg.stat().st_size > config.REGISTRY_MAX_BYTES:
            _atomic.replace(reg, _safe("registry.jsonl.1"))
    except OSError:
        pass


# --- probe retention ---------------------------------------------------------
#: A probe chat is a few hundred bytes (the prober's MARK_* pair is 325-391B), so its
#: frontmatter + marker both live well inside one head read — a runaway file is never loaded
#: whole just to classify it (the same discipline as chat_history's own _META_READ_CAP).
_PROBE_CHAT_HEAD_CAP = 64 * 1024
#: …and the FRONTMATTER alone (which is all the runtime gate needs) sits in the first few
#: hundred bytes. The sweep walks the WHOLE chat store, which on the operator's archive is
#: thousands of files, so the cheap gate is read first and only a shell-runtime chat is ever
#: read past this.
_PROBE_CHAT_FM_CAP = 4 * 1024


def _probe_chat_gc(now: float, live_pane_ids: set) -> int:
    """Delete the CHAT-side siblings of probe panes, through the ONE sanctioned door.

    A probe shell pane mints a ``chat_history`` file as well as a recording, and those outlive
    the recording (nothing else ever deletes them). A chat is taken only when EVERY gate holds:

      * ``runtime: shell`` in its frontmatter — an agent's chat is never a candidate, whatever
        else is true of it;
      * its pane is NOT live and its recording is NOT open — a pane the recorder has not sealed
        is never touched;
      * it is PROBE evidence: either the file carries one of the prober's own markers
        (``probe.PROBE_CHAT_MARKERS``), or its pane maps to a probe-flagged recording, or the
        pane has no recording left at all (the probe's recording already went);
      * and it has not been written for ``RECORDER_PROBE_RETAIN_S`` (1 day).

    The delete itself is ``chat_history.store.delete_chat`` — part 2's door, which owns the
    tool/code siblings and the ``_compacted`` sidecar. Nothing here unlinks a file: this module
    decides WHICH chat, that module decides HOW. Returns how many chats were deleted; never
    raises (a GC hiccup must not cost the rest of the retention phase)."""
    if not getattr(config, "CHAT_HISTORY_ENABLED", False):
        return 0
    try:
        from chat_history import store as chat_store
    except Exception as exc:   # noqa: BLE001 — no chat store, nothing to collect
        log.warning("recorder: probe chat GC unavailable (%s)", exc)
        return 0
    cutoff = now - float(config.RECORDER_PROBE_RETAIN_S)
    try:
        paths = sorted(Path(config.CHAT_HISTORY_DIR).glob("*.md"))
    except OSError:
        return 0
    deleted = 0
    for path in paths:
        try:
            # A ``<…>_compacted.md`` sidecar yields no chat id here (the id regex requires
            # ``<id>.md$``) — it is never a candidate of its own; delete_chat takes it with
            # its parent.
            chat_id = chat_store._chat_id_from_path(path)   # noqa: SLF001 (recorder/ owns the sweep,
            if not chat_id:                                 # chat_history/ owns the delete)
                continue
            st = path.stat()
            if st.st_mtime >= cutoff:
                continue
            with open(path, "rb") as fh:
                fm = chat_store._parse_frontmatter(       # noqa: SLF001 (same precedent)
                    fh.read(_PROBE_CHAT_FM_CAP).decode("utf-8", "replace"))
                if str(fm.get("runtime") or "").strip().lower() != _probe.SHELL_KIND:
                    continue                              # an agent chat costs nothing but this
                fh.seek(0)
                head = fh.read(_PROBE_CHAT_HEAD_CAP).decode("utf-8", "replace")
            pane_id = str(fm.get("pane_id") or fm.get("addr") or "").strip()
            if pane_id and pane_id in live_pane_ids:
                continue
            found = _locate_meta(pane_id) if pane_id else None
            if found is not None and not found[1]:
                continue        # the recording is still OPEN — the pane may yet be alive
            recording_says_probe = bool(pane_id) and (found is None or _probe.probe_flag(found[0]))
            if not (recording_says_probe
                    or any(m in head for m in _probe.PROBE_CHAT_MARKERS)):
                continue
            res = chat_store.delete_chat(chat_id)
            if res.get("ok"):
                deleted += 1
            else:
                log.warning("recorder: probe chat GC could not delete %s (%s)",
                            chat_id, res.get("error"))
        except Exception as exc:  # noqa: BLE001 — one bad chat never stops the sweep
            log.warning("recorder: probe chat GC failed for %s (%s)", path.name, exc)
    return deleted


def _retention_phase(now: float, live_pane_ids=None) -> None:
    """Time-gated (<=1 run/hour): age purge, PROBE purge, probe chat GC, size purge (oldest-first),
    registry rotation.

    The probe passes sit between the age purge and the size pass on purpose (§2/traps): they free
    budget so the size pass has less real history to eat, and they can never starve the recorder's
    own retention because they only ever take rows the fingerprint already called junk.

    ``live_pane_ids`` is the sync's live set, threaded through so the chat GC can refuse to touch a
    pane that is still running. Omitted (a direct call), it degrades to "nothing is live" — the
    recording purges do not need it, and the chat GC still checks the recording's open/closed state.
    """
    global _last_retention
    if _last_retention and (now - _last_retention) < 3600.0:
        return
    _last_retention = now
    live = set(live_pane_ids or ()) | set(_open_index.keys())
    metas = _closed_metas_oldest_first()
    # age: delete closed older than RECORDER_RETAIN_DAYS
    cutoff = now - config.RECORDER_RETAIN_DAYS * 86400.0
    survivors = []
    for ts, base, meta in metas:
        if ts < cutoff:
            _delete_closed(base, now)
        else:
            survivors.append((ts, base, meta))
    # probe: delete closed PROBE recordings older than RECORDER_PROBE_RETAIN_S (default 1 day).
    # Only the flag decides — a non-probe shell aged 30 days is left to the normal age purge above.
    probe_cutoff = now - float(config.RECORDER_PROBE_RETAIN_S)
    kept = []
    purged = 0
    for ts, base, meta in survivors:
        if ts < probe_cutoff and _probe.probe_flag(meta):
            _delete_closed(base, now)
            purged += 1
        else:
            kept.append((ts, base, meta))
    survivors = kept
    chats = _probe_chat_gc(now, live)
    # ONE summary line per sweep — including a zero one. A deleting sweep that says nothing is
    # indistinguishable from a sweep that never ran (observability rule).
    log.info("recorder: probe-purge: %d recordings, %d chats", purged, chats)
    # size: oldest-first delete beyond RECORDER_DIR_MAX_BYTES (whole store budget)
    if _dir_size(_root()) > config.RECORDER_DIR_MAX_BYTES:
        for ts, base, meta in survivors:
            if _dir_size(_root()) <= config.RECORDER_DIR_MAX_BYTES:
                break
            _delete_closed(base, now)
    _rotate_registry(now)


# --- the once-per-history-pass entry point -----------------------------------

def sync(panes, captures: dict, now: float) -> bool:
    """Record one history pass. NEVER raises (R2): each phase is independently guarded.

    Returns True when the pass ran, False when it was skipped (recorder disabled, or another pass
    held the lock) — the history-pass gate trusts only frames a pass that RAN ingested.

    panes:    the list_panes_rich() dicts (pane_id/agent_kind/command/cwd/created_at/…).
    captures: {pane_id: rendered_capture_str} collected during the SAME poll loop.
    now:      wall-clock seconds (the poller's _now().timestamp()).

    Phases (§7a): ingest, classify dead rows, seal (immediate crash or N3 two-sync
    disappearance debounce + the PROBE stamp),
    retention (<=1/hr: age purge, probe purge, probe chat GC, size purge, registry rotation).
    A complete no-op when RECORDER_ENABLED is False — including NO dir creation (kill-switch).
    Overlapping calls (two poll loops share _poll_once) SKIP via a non-blocking lock —
    the skipped pass's captures re-arrive with the next tick (blind-audit P2 hardening).
    """
    if not config.RECORDER_ENABLED:
        return False
    if not _SYNC_LOCK.acquire(blocking=False):
        return False
    try:
        _sync_impl(panes, captures, now)
    finally:
        _SYNC_LOCK.release()
    return True


def _sync_impl(panes, captures: dict, now: float) -> None:
    try:
        _ensure_dirs()
    except Exception as exc:  # noqa: BLE001
        log.warning("recorder: could not ensure dirs (%s)", exc)
        return

    # First pass after a (re)start: adopt pre-existing open/ recordings so dead orphans get sealed.
    try:
        _reconcile_open_dir()
    except Exception as exc:  # noqa: BLE001
        log.warning("recorder: open-dir reconcile failed (%s)", exc)

    live_ids = set()
    dead_rows = {}
    trusted_enumeration = bool(getattr(panes, "enumeration_ok", True))
    # ingest phase — per pane, individually guarded so one bad pane never stops the rest.
    for pane in (panes or []):
        sid = pane.get("pane_id") if isinstance(pane, dict) else None
        if not sid:
            continue
        is_dead = bool(pane.get("dead"))
        if is_dead:
            # ptyd retains an exited row briefly.  A recording already crash-sealed in this
            # process — or durably before an observatory restart — must not be re-created and
            # warned about on every retained-row poll.
            if sid in _finalized_ids:
                continue
            found = _locate_meta(sid)
            if found is not None and found[1] and found[0].get("state") in ("crashed", "closed"):
                _finalized_ids[sid] = str(found[0]["state"])
                continue
            dead_rows[sid] = pane
        else:
            # Production ids are never reused; this makes synthetic/recovery fixtures honest if
            # a positively alive row nevertheless arrives for a previously finalized id.
            _finalized_ids.pop(sid, None)
            live_ids.add(sid)
        cap = captures.get(sid)
        try:
            if cap is UNCHANGED:
                _ingest_unchanged(sid, pane)
            else:
                _ingest_one(sid, pane, cap or "", now)
            _ingest_failed.discard(sid)
        except Exception as exc:  # noqa: BLE001
            _ingest_failed.add(sid)
            log.warning("recorder: ingest failed for %s (%s)", sid, exc)

    # An untrusted/malformed ptyd response cannot prove either death or absence.  Captures from
    # usable rows may still be ingested above, but every terminal-state transition freezes.
    if trusted_enumeration:
        try:
            _seal_phase(live_ids, dead_rows, now,
                        getattr(panes, "closed_on_request", None) or {})
        except Exception as exc:  # noqa: BLE001
            log.warning("recorder: seal phase failed (%s)", exc)

    # retention phase — guarded as a whole. live_ids rides along so the probe chat GC can refuse
    # to collect a pane that is still running.
    try:
        _retention_phase(now, live_ids)
    except Exception as exc:  # noqa: BLE001
        log.warning("recorder: retention phase failed (%s)", exc)


# --- readers (open/ then closed/; retry the other dir once on ENOENT) --------

def _read_log_lines(path: Path) -> Optional[list]:
    """Lines of one log file, or None if it does NOT exist (so the caller can retry the
    other dir), or [] if it exists but is unreadable."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().splitlines()
    except FileNotFoundError:
        return None
    except OSError:
        return []


def tail_lines(sid: str, n: Optional[int] = None) -> list:
    """The recorded rendered lines for a sid (open first, then closed). [] if none.

    A reader can race an in-flight seal (the file moves open/ -> closed/ between our two
    stats). On FileNotFoundError we retry the OTHER dir once, then degrade to [] (§7a).
    """
    if not config.RECORDER_ENABLED:
        return []
    try:
        _log_path(sid)   # validates the sid (raises on traversal) — readers DEGRADE,
    except Exception:    # never raise to a route (docstring contract; blind-audit P2)
        return []
    # open/ first, then closed/. None from _read_log_lines == "didn't exist" -> try the other.
    for primary in (False, True):
        lines = _read_log_lines(_log_path(sid, closed=primary))
        if lines is None:
            lines = _read_log_lines(_log_path(sid, closed=not primary))   # seal-race retry
        if lines:
            return lines[-n:] if n else lines
    return []


def tail_info(sid: str) -> dict:
    """Lightweight stat of a sid's recorded log: ``{"size": int, "mtime": float, "exists": bool}``.

    The PUBLIC stat seam for the loop engine's delay/anti-retrigger signal: the engine watches the
    log's growth (size/mtime) without re-resolving the raw ``pane_logs/open/<sid>.log`` path or
    re-implementing the open->closed / seal-race fallback itself (``tail_lines`` returns text only).
    Open first, then closed; degrades to a zeroed/absent result, never raises (reader contract).
    """
    absent = {"size": 0, "mtime": 0.0, "exists": False}
    if not config.RECORDER_ENABLED:
        return absent
    try:
        _log_path(sid)   # validate sid (raises on traversal) — readers DEGRADE, never raise
    except Exception:
        return absent
    for closed in (False, True):
        try:
            st = _log_path(sid, closed=closed).stat()
        except (FileNotFoundError, OSError):
            continue
        return {"size": int(st.st_size), "mtime": float(st.st_mtime), "exists": True}
    return absent


def has(sid: str) -> bool:
    """True if a recording (open OR closed, incl. collision-suffixed) exists for this sid."""
    if not config.RECORDER_ENABLED:
        return False
    try:
        if _log_path(sid).exists() or _log_path(sid, closed=True).exists():
            return True
        return any(_log_path(f"{sid}-{n}", closed=True).exists() for n in (2, 3))
    except Exception:    # crafted sid -> degrade False, never raise (blind-audit P2)
        return False


def list_recordings() -> list:
    """All recordings' meta, newest-first, each flagged open/closed (§7e /api/recordings).

    Newest-first by closed_at (closed) or first_seen (open). Read-only; degrades to [].

    Every row carries ``probe`` (the test-artefact flag). Sealed metas have it stamped; anything
    sealed before that shipped — and every still-OPEN recording, which is only flagged when it
    closes — gets it computed HERE by ``probe.probe_flag``. That is the whole backfill: a derived
    read, never a rewrite of an old meta (this reader must stay read-only)."""
    if not config.RECORDER_ENABLED:
        return []
    out = []
    for closed, d in ((False, _open_dir()), (True, _closed_dir())):
        try:
            metas = [p for p in d.iterdir() if p.name.endswith(".meta.json")]
        except OSError:
            continue
        for mp in metas:
            meta = _read_json(mp)
            if not meta:
                continue
            base = mp.name[: -len(".meta.json")]
            row = dict(meta)
            row["sid"] = meta.get("sid") or base
            row["file_sid"] = base   # the on-disk name (may carry a -N collision suffix)
            row["open"] = not closed
            row["state"] = str(meta.get("state") or ("open" if not closed else "closed"))
            row["probe"] = _probe.probe_flag(meta)
            row["sort_ts"] = (meta.get("closed_at") if closed else meta.get("first_seen")) or 0.0
            out.append(row)
    out.sort(key=lambda r: r.get("sort_ts") or 0.0, reverse=True)
    return out


def _locate_meta(sid: str):
    """``(meta, closed, file_sid)`` for one sid, or None — the ONE lookup order every
    single-recording reader shares: the literal sid (open, then closed), then the closed
    collision variants (``<sid>-2``/``-3``). Read-only; degrades to None, never raises."""
    if not config.RECORDER_ENABLED:
        return None
    try:
        _meta_path(sid)  # validates the sid (raises on traversal) — degrade, never raise
    except Exception:
        return None
    for closed in (False, True):
        meta = _read_json(_meta_path(sid, closed=closed))
        if meta is not None:
            return meta, closed, sid
    for n in (2, 3):
        base = f"{sid}-{n}"
        meta = _read_json(_meta_path(base, closed=True))
        if meta is not None:
            return meta, True, base
    return None


def get_recording(sid: str) -> Optional[dict]:
    """Meta + rendered lines for one sid (open or closed), for the /recordings/{sid} page.
    Tries the literal sid, then the closed-collision variants. None if nothing found."""
    found = _locate_meta(sid)
    if found is None:
        return None
    meta, closed, file_sid = found
    meta = dict(meta)
    meta["state"] = str(meta.get("state") or ("closed" if closed else "open"))
    lines = (tail_lines(sid) if file_sid == sid
             else (_read_log_lines(_log_path(file_sid, closed=True)) or []))
    return {"meta": meta, "lines": lines, "open": not closed, "file_sid": file_sid}


def get_recording_meta(sid: str) -> Optional[dict]:
    """One recording's META ONLY — the cheap half of ``get_recording`` (no log read at all).

    For callers that need a single session's registry facts (label / cwd / kind / stamps),
    e.g. the Closed Sessions row topic fallback: reading ~50 small meta files is cheap where
    ``list_recordings`` (every meta on disk) or ``get_recording`` (the whole transcript)
    would not be. ``{**meta, open, file_sid}``; None if nothing found."""
    found = _locate_meta(sid)
    if found is None:
        return None
    meta, closed, file_sid = found
    return {**meta,
            "state": str(meta.get("state") or ("closed" if closed else "open")),
            "open": not closed, "file_sid": file_sid}


# --- test/maintenance hook ---------------------------------------------------

def _reset_state() -> None:
    """Clear the module-level RAM singletons (open_index + retention clock). For tests
    that monkeypatch config.RECORDER_DIR between cases — never called in production."""
    global _last_retention
    _open_index.clear()
    _finalized_ids.clear()
    _ingest_failed.clear()
    _last_retention = 0.0
