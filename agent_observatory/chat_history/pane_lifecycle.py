"""Provider/chat-history lifecycle around a pane's destructive close.

The observatory action owns the PTY kill; this sibling writer package owns the bounded ledger
drain, final provider read, hold parking, and durable registry retirement on either side of it.
Keeping the phases explicit preserves the identity gate: a warning here never selects or kills a
different pane, and a successful kill is followed by retirement even if final archival evidence is
imperfect.
"""
from __future__ import annotations

import collections
import contextlib
import logging
import threading

from observatory import config

from . import ledger_consumer
from . import provider_coordinator
from . import provider_session_registry as registry

log = logging.getLogger("agent_observatory")


def _pane_id(row) -> str:
    return str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()


# --- explicit closes in flight (capacity card 2, audit rework #2) ---------------------------
#
# From BEFORE its ptyd kill until AFTER its final provider read, retirement and recorder seal, a
# pane an operator is closing belongs to that close and nobody else:
#   * GC (``after_crash_many``) never retires it as crashed / missing. The check runs under the
#     pane's lifecycle guard, so GC sees it either closing (skip) or already retired (skip);
#   * the history pass shows the recorder the pane as still there and unchanged
#     (``runtime/loops._hold_closing_panes``), so the recorder never seals it from ptyd's
#     absence / closed-on-request evidence before the close seals it itself.
# The close's own steps may stall (a slow kill, a sibling's kill in a bulk close, a slow final
# read): the pane stays protected for as long as its close runs.
_CLOSING: dict = {}               # pane id -> (owner token, the close's captured row)
_CLOSING_LOCK = threading.Lock()


def begin_close(rows, owner) -> set:
    """Claim these panes for the close ``owner`` (any object unique to that close). Call BEFORE
    any of them is killed. Returns the ids this close now owns. A pane another close already
    owns, or one a close has already sealed, is NOT claimed, and this close must refuse it before
    touching it (audit reworks #3 and #5: a second or late close of the same pane must never take
    over, clear or undo the first close's protection)."""
    owned = set()
    with _CLOSING_LOCK:
        for row in rows or ():
            pane_id = _pane_id(row)
            if not pane_id or pane_id in _CLOSING or pane_id in _SEALED:
                # owned by another close, or already closed and sealed by one: a request that
                # passed its existence gate before that close won must not claim it (audit
                # rework #5) — and the sealed mark is NEVER cleared, so outstanding history
                # passes keep dropping their stale rows for it (ptyd ids are never reused)
                continue
            _CLOSING[pane_id] = (owner, dict(row))
            owned.add(pane_id)
    return owned


def end_close(pane_ids, owner) -> None:
    """``owner``'s close of these panes is over (sealed and retired, or failed): GC owns them
    again. Only the owning close can release a pane."""
    with _CLOSING_LOCK:
        for pane_id in pane_ids or ():
            entry = _CLOSING.get(str(pane_id))
            if entry is not None and entry[0] is owner:
                del _CLOSING[str(pane_id)]
                _OFFERED.pop(str(pane_id), None)
                _FED.pop(str(pane_id), None)


# --- a closing pane's frames, in fetch order (audit rework #6) ------------------------------
#
# While a pane is being closed, two readers capture it: the history pass (any number of times)
# and the close itself (once, just before its kill). The recorder appends what a frame shows
# beyond the frame before it, so it must get them in fetch order — an older frame after a newer
# one reads as a repaint and is appended again — and the newest frame read before the kill must
# reach it before the seal, even if the pass that read it is still on its way. Every frame carries
# its read number: ptyd's serve order for that pane (``holo_terminal`` STRIP READ ORDER; request
# start times are NOT that order, audit rework #7). A frame counts as fed only when the recorder
# ingested it. For closing panes only:
#   * the history pass OFFERS each frame it captured (``offer_frame``), and records what it fed
#     (``frame_fed``); it never feeds a frame older than the newest one fed (``last_fed``);
#   * the close, inside ``recorder_view`` and before the seal, feeds the newest of its own frame
#     and the newest offered one (``newest_offered``) when that is newer than ``last_fed``.
_OFFERED: dict = {}               # pane id -> (frame tail, read number) newest offered
_FED: dict = {}                   # pane id -> read number of the newest frame the recorder took


def offer_frame(pane_id, frame, seq) -> None:
    """A history pass captured ``frame`` of this pane (read number ``seq``). Kept
    only while the pane is being closed, newest first."""
    if seq is None:
        return
    with _CLOSING_LOCK:
        pid = str(pane_id)
        if pid not in _CLOSING:
            return
        held = _OFFERED.get(pid)
        if held is None or seq > held[1]:
            _OFFERED[pid] = (frame, seq)


# A pass's frame is offered only AFTER its read returns. A pass slowed between the two (a busy
# GIL, a loaded CI runner) could offer a frame read before the kill only after the close had
# sealed without it, losing the pane's last lines (macOS CI, 2026-12-15). So every history-pass
# read is counted from before the read until after its offer (``pass_read``), and the close, once
# its kill has landed (no later read can show new text), waits for that pane's count to reach
# zero before it feeds the newest frame and seals (``wait_pass_reads``), with a bound.
_READING: dict = {}               # pane id -> history-pass reads begun, not yet offered
_READS_DONE = threading.Condition(_CLOSING_LOCK)


@contextlib.contextmanager
def pass_read(pane_id):
    """Hold around a history pass's read of a pane AND its ``offer_frame`` call."""
    pid = str(pane_id)
    with _CLOSING_LOCK:
        _READING[pid] = _READING.get(pid, 0) + 1
    try:
        yield
    finally:
        with _CLOSING_LOCK:
            left = _READING.get(pid, 0) - 1
            if left > 0:
                _READING[pid] = left
            else:
                _READING.pop(pid, None)
            _READS_DONE.notify_all()


def wait_pass_reads(pane_id, timeout: float) -> bool:
    """Wait up to ``timeout`` s until no history-pass read of this pane is between its read and
    its offer. True when none is; False when the wait ran out (the close seals regardless)."""
    pid = str(pane_id)
    with _CLOSING_LOCK:
        return _READS_DONE.wait_for(lambda: not _READING.get(pid), timeout=max(0.0, timeout))


def newest_offered(pane_id):
    with _CLOSING_LOCK:
        return _OFFERED.get(str(pane_id))


def frame_fed(pane_id, seq) -> None:
    """The recorder ingested a frame of this pane with read number ``seq`` (closing panes only).
    Call inside ``recorder_view``."""
    if seq is None:
        return
    with _CLOSING_LOCK:
        pid = str(pane_id)
        if pid in _CLOSING and seq > _FED.get(pid, float("-inf")):
            _FED[pid] = seq


def last_fed(pane_id):
    with _CLOSING_LOCK:
        return _FED.get(str(pane_id))


def is_closing(pane_id) -> bool:
    with _CLOSING_LOCK:
        return str(pane_id) in _CLOSING


def closing_rows() -> dict:
    """``{pane id: captured row}`` of every explicit close in flight (a snapshot)."""
    with _CLOSING_LOCK:
        return {k: dict(v[1]) for k, v in _CLOSING.items()}


# --- panes an explicit close has sealed (audit rework #4) ----------------------------------
#
# A history pass lists and captures panes, then hands them to the recorder. If an explicit close
# kills and SEALS a pane in between, the pass's row for it is stale: handed to the recorder it
# would read as a live pane and open a second recording of the same id (start-commit race). ptyd
# ids are never reused, so an id a close has sealed can never be live again: the history pass
# drops its rows (``runtime/loops._hold_closing_panes``). ``recorder_view()`` serializes the
# close's seal with the history pass's "filter + recorder sync", so a seal can never land
# between the two. Lock order: this lock, then the recorder's own.
_SEALED: "collections.OrderedDict[str, None]" = collections.OrderedDict()
_SEALED_MAX = 4096                # far more closes than one history pass can span
_RECORDER_VIEW_LOCK = threading.RLock()


@contextlib.contextmanager
def recorder_view():
    """Hold while sealing a closed pane, or while filtering a pass's rows and syncing them."""
    with _RECORDER_VIEW_LOCK:
        yield


def mark_sealed(pane_ids) -> None:
    """These panes' recordings were sealed by their explicit close. Call inside ``recorder_view``."""
    with _CLOSING_LOCK:
        for pane_id in pane_ids or ():
            _SEALED[str(pane_id)] = None
            _SEALED.move_to_end(str(pane_id))
        while len(_SEALED) > _SEALED_MAX:
            _SEALED.popitem(last=False)


def _reset_close_state() -> None:
    """Forget every close claim and sealed mark — for tests only, which reuse pane ids (ptyd
    never does)."""
    with _CLOSING_LOCK:
        _CLOSING.clear()
        _SEALED.clear()
        _OFFERED.clear()
        _FED.clear()
        _READING.clear()


def is_sealed(pane_id) -> bool:
    with _CLOSING_LOCK:
        return str(pane_id) in _SEALED


def sealed_ids() -> set:
    with _CLOSING_LOCK:
        return set(_SEALED)


def _archive_kind(row) -> bool:
    kind = str((row or {}).get("agent_kind") or (row or {}).get("runtime") or "").lower()
    kinds = {str(v).strip().lower()
             for v in getattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ())}
    return kind in kinds


def before_close(row: dict) -> dict:
    """Drain committed input, then give this provider pane one ordinary alignment pass."""
    pane_id = _pane_id(row)
    warnings = []
    consumer_ran = False
    archive_finalized = True
    if _archive_kind(row):
        consumer_ran = True
        try:
            consumed = ledger_consumer.consume_pane(row)
            if consumed.get("error") or consumed.get("gap") or consumed.get("overflow_pending"):
                archive_finalized = False
                detail = consumed.get("error")
                if not detail and consumed.get("gap"):
                    detail = f"gap={consumed.get('gap')}"
                if not detail and consumed.get("overflow_pending"):
                    detail = "overflow pending"
                warnings.append("ledger final drain incomplete: " + str(detail))
        except Exception as exc:  # noqa: BLE001 — a drain warning must not suppress the close
            archive_finalized = False
            warnings.append(f"ledger final drain raised: {exc}")
    try:
        report = provider_coordinator.tick_pane(row, ledger_swept=consumer_ran)
        if report.get("error") or report.get("failed"):
            archive_finalized = False
            warnings.append("provider pre-close tick incomplete: " + str(
                report.get("error") or report.get("failed")))
    except Exception as exc:  # noqa: BLE001
        archive_finalized = False
        warnings.append(f"provider pre-close tick raised: {exc}")
    return {"archive_finalized": archive_finalized,
            "archive_warning": "; ".join(warnings) if warnings else ""}


@contextlib.contextmanager
def _pane_guards(pane_ids):
    """Hold the coordinator's per-pane lifecycle guard of every pane in ``pane_ids``.

    Taken in sorted order: every other holder takes ONE pane guard at a time (plus the
    fleet-wide bind lock inside it), so a batch taking several in a fixed order cannot deadlock
    with them or with another batch."""
    with contextlib.ExitStack() as stack:
        for pane_id in sorted({str(p) for p in pane_ids}):
            stack.enter_context(provider_coordinator.lifecycle_guard(pane_id))
        yield


def after_close(row: dict, *, reason: str = "observatory_close") -> dict:
    """Final read-only provider pass, park all refusals, then durably retire the row."""
    return after_close_many([row], reason=reason).get(
        _pane_id(row), {"provider_retired": False, "archive_warning": ""})


def after_close_many(rows, *, reason: str = "observatory_close") -> dict:
    """``after_close`` for several killed panes, with ONE registry retirement write for all of
    them (capacity card 2: a bulk close of K panes used to pay K full registry rewrites).

    Each pane gets exactly the single-pane treatment — its final provider pass, then retirement —
    and its own ``{provider_retired, archive_warning}`` answer, keyed by pane id. Every pane's
    lifecycle guard is held from its final pass until the shared retirement has landed, so no
    archive tick can cross any of these terminal edges (the guarantee ``after_close`` always
    gave, per pane)."""
    rows = [r for r in (rows or []) if _pane_id(r)]
    results: dict = {}
    warnings: dict = {}
    to_retire = []
    # The archive sweep and close action are independent ``to_thread`` workers.  Keep the last
    # cursor pass and registry retirement in one coordinator transaction so no stale tick can
    # cross the terminal lifecycle edge.
    with _pane_guards(_pane_id(r) for r in rows):
        for row in rows:
            pane_id = _pane_id(row)
            if pane_id in results or any(pane_id == p for p, _r, _s in to_retire):
                continue
            record = registry.lookup(pane_id)
            if not isinstance(record, dict) or record.get("retired_at"):
                results[pane_id] = {"provider_retired": False, "archive_warning": ""}
                continue
            pane_warnings = warnings.setdefault(pane_id, [])
            if record.get("effective_source") == "provider" and not record.get("retired_at"):
                try:
                    report = provider_coordinator.tick_pane(row, final=True)
                    if report.get("error") or report.get("failed"):
                        pane_warnings.append("provider final tick incomplete: " + str(
                            report.get("error") or report.get("failed")))
                except Exception as exc:  # noqa: BLE001 — retirement must still stop resurrection
                    pane_warnings.append(f"provider final tick raised: {exc}")
            to_retire.append((pane_id, reason, (row or {}).get("created_at")))
        retired = _retire_batch(to_retire, warnings, "provider retirement persist raised")
    for pane_id, _reason, _started in to_retire:
        row_out = retired.get(pane_id)
        results[pane_id] = {
            "provider_retired": bool(row_out and row_out.get("retired_at")),
            "archive_warning": "; ".join(warnings.get(pane_id) or []),
        }
    return results


def _retire_batch(items, warnings: dict, what: str) -> dict:
    """``registry.mark_retired_many`` with a per-pane warning instead of an exception."""
    if not items:
        return {}
    try:
        return registry.mark_retired_many(items)
    except Exception as exc:  # noqa: BLE001
        for pane_id, _reason, _started in items:
            warnings.setdefault(pane_id, []).append(f"{what}: {exc}")
        return {}


def after_crash(row: dict, *, reason: str = "pane_crashed") -> dict:
    """Durably retire an unexpectedly dead pane without running provider binding again.

    A normal close gets a bounded final provider read because a live CLI can still flush a
    trailing reply.  A dead/missing process cannot supply new binding evidence.  Calling
    ``tick_pane`` here would let that corpse acquire ``transcript_never_appeared`` or another
    fallback verdict after its actual cause was already known, so the crash door crosses the
    same coordinator transaction boundary and retires directly.
    """
    return after_crash_many([(row, reason)]).get(
        _pane_id(row), {"provider_retired": False, "archive_warning": ""})


def after_crash_many(rows_and_reasons) -> dict:
    """``after_crash`` for several dead panes with ONE registry retirement write (a GC sweep that
    finds K dead or missing panes). Per-pane answers exactly as ``after_crash``, keyed by id."""
    pairs = [(row, reason) for row, reason in (rows_and_reasons or ()) if _pane_id(row)]
    results: dict = {}
    warnings: dict = {}
    to_retire = []
    with _pane_guards(_pane_id(row) for row, _reason in pairs):
        for row, reason in pairs:
            pane_id = _pane_id(row)
            if pane_id in results or any(pane_id == p for p, _r, _s in to_retire):
                continue
            if is_closing(pane_id):
                # an explicit close owns this pane until it has retired it (observatory_close)
                results[pane_id] = {"provider_retired": False, "archive_warning": "",
                                    "skipped": "explicit_close_in_flight"}
                continue
            record = registry.lookup(pane_id)
            if not isinstance(record, dict) or record.get("retired_at"):
                results[pane_id] = {"provider_retired": False, "archive_warning": ""}
                continue
            to_retire.append((pane_id, reason, (row or {}).get("created_at")))
        retired = _retire_batch(to_retire, warnings, "provider crash retirement persist raised")
    for pane_id, _reason, _started in to_retire:
        row_out = retired.get(pane_id)
        results[pane_id] = {
            "provider_retired": bool(row_out and row_out.get("retired_at")),
            "archive_warning": "; ".join(warnings.get(pane_id) or []),
        }
    return results


def _row_from_record(pane_id: str, record: dict) -> dict:
    return {
        "pane_id": pane_id,
        "addr": pane_id,
        "agent_kind": str(record.get("cli") or ""),
        "runtime": str(record.get("cli") or ""),
        "command": str(record.get("cli") or ""),
        "cwd": record.get("cwd"),
        "created_at": record.get("session_started_at"),
        "dead": True,
    }


def reconcile_live_panes(panes, *, now_epoch=None) -> dict:
    """Retire dead rows immediately and missing rows after two positive sweeps."""
    # This is the terminal lifecycle boundary, so it independently enforces the enumeration
    # provenance even though the archive-loop caller performs the same guard.  A malformed HTTP
    # 200 can map to an empty list for display purposes; it is NOT positive proof that every
    # registered provider pane disappeared, and direct/reused callers must not turn it into one.
    if not getattr(panes, "enumeration_ok", True):
        return {"candidates": [], "retired": [], "crashed": [], "warnings": {},
                "skipped": "untrusted_enumeration"}
    dead_rows = {
        _pane_id(row): row for row in (panes or [])
        if isinstance(row, dict) and _pane_id(row) and bool(row.get("dead"))
    }
    retired = []
    crashed = []
    warnings = {}

    def _collect(results: dict) -> None:
        for pane_id, result in results.items():
            if result.get("provider_retired"):
                retired.append(pane_id)
                crashed.append(pane_id)
            if result.get("archive_warning"):
                warnings[pane_id] = result["archive_warning"]

    # A ptyd ``alive:false`` row is positive process-exit evidence.  Retire it before the
    # coordinator tick later in this sweep, with no binding/fallback pass after death. All the
    # sweep's dead panes retire in ONE registry write (capacity card 2).
    if dead_rows:
        _collect(after_crash_many([(row, "pane_crashed") for row in dead_rows.values()]))

    live_rows = [row for row in (panes or [])
                 if not (isinstance(row, dict) and bool(row.get("dead")))]
    candidates = registry.reconcile_live_panes(live_rows, now_epoch=now_epoch)
    missing = []
    for pane_id in candidates.get("retire") or []:
        record = registry.lookup(pane_id)
        if not isinstance(record, dict) or record.get("retired_at"):
            continue
        missing.append((_row_from_record(pane_id, record), "gc_missing_pane"))
    if missing:
        _collect(after_crash_many(missing))
    return {"candidates": candidates.get("candidates") or [],
            "retired": retired, "crashed": crashed, "warnings": warnings}
