"""chat_history/ledger_consumer.py — the DIRECT-TERMINAL door, read honestly.

WHY THIS EXISTS. A human turn enters a pane through two doors (``chat_history/ingress.py``).
The sendbox door is already synchronous: the route persists ptyd's committed ledger event
before it answers. The direct-terminal door — someone typing into the pane — had its events
recorded by ptyd's input ledger (``pty_terminal/ptyd/input_ledger.py``) and read by NOBODY:
``runtime/story_once`` scraped the rendered SCREEN every ~8 s and inferred turns by ordinal
position, a path that cannot tell an echo from a repeat, has no notion of having missed
anything, and is blind on the CLIs that never paint the submitted prompt (codex) or cannot
express the same message twice (grok, antigravity). This module is the reader that replaces
that inference: it consumes the ledger forward and lets ``input_seq`` be the turn identity.

THE CHECKPOINT IS A DURABLE, SESSION-SCOPED CURSOR — NOT the chat file. The ``.md`` records
only ACCEPTED chat turns, and most ledger events are not chat: controls, ``/model``,
approvals and blanks leave no mark there, so a ``.md``-derived floor could never advance
past them (and would re-quarantine the whole tail of every session after every restart).
The cursor lives in ``<CHAT_HISTORY_DIR>/_ledger_consumer/<sid>__<session_started_at>.json``:

  * key   = ``(session_id, session_started_at)`` — the concrete PTY session INSTANCE, so a
    recycled session id or a ptyd restart can never inherit another session's cursor;
  * value = the highest FULLY PROCESSED global ``input_seq``, plus the durable audit trail
    for everything that was processed but is not a chat turn (below).

The ``.md`` keeps its own job: idempotency for accepted turns, through the store's
``source#seq`` replay gate seeded from disk (``store._seed_ledger_keys``). That gate is
also what makes the consumer the REPAIR path for the sendbox door — events are processed
across BOTH sources, never filtered, so a sendbox event whose synchronous write failed is
appended here exactly as the route would have appended it.

PER LIVE AGENT PANE, PER TICK, events are handled in global seq order:

  * ``gap > 0``        — retention discarded events after the cursor before we arrived.
    PERSISTED (a gap record in the session state, deduped by cursor position, so it
    survives restarts without duplicating) AND surfaced (log + tick result). A short
    answer and a complete one look identical; pretending no input was missed is how
    turns silently vanish.
  * ``mixed=True``     — more than one writer composed the submitted line (a machine left
    bytes in the shared line editor). Committed by ptyd because it really was submitted,
    kept here OUT of the transcript: quoting it would put a machine's words in the
    operator's mouth. DURABLY quarantined, never a user turn. (``mixed`` is a fact of the
    ledger event, never a classifier verdict.)
  * unknown ``source`` — the ledger promises ``observatory_sendbox`` | ``direct_terminal``.
    Anything else means the wire contract broke upstream: durably quarantined, never guessed.
  * blank after strip  — cursor only. The durable cursor already records that the event was
    processed; a receipt here is audit trail, not correctness (the ledger never commits
    blank texts, so this is defensive).
  * a clean SENDBOX event — a declared composer turn. NOT classified: the composer door
    already did (the route appends any non-mixed sendbox event, so the repair path must
    accept exactly what the synchronous path would have written).
  * a clean DIRECT event — a human keyboard submission CANDIDATE, not automatically a chat
    message: ``/model``, approval answers and menu choices end with Enter too. The
    injected classification predicate decides.

CLASSIFICATION IS INJECTED: ``classify(event, pane_ctx) -> CHAT | CONTROL | NOT_CHAT``.
``chat`` lands in the transcript; ``control`` (confidently a CLI control — a ``/`` or
``!`` command in every supported CLI) and ``not_chat`` (rejected on doubt — a bare
approval/menu token is an approval answer at a permission prompt and a message to the
model in shapes no CLI-agnostic rule can tell apart) are both durably quarantined with
their reason, because a quarantined genuine turn sits in recoverable records while a
control written into history is a fabrication the operator never said. The per-CLI
predicates — which approval shapes each CLI actually uses, evidenced by capture — are
their own card; ``pane_ctx`` already carries ``runtime`` so a dispatching predicate can
slot in without a signature change.

THE CRASH CONTRACT. For every event: durable outcome FIRST, cursor SECOND, and the cursor
never advances before the outcome. Concretely the batch mutates the session state
(quarantine/gap records + cursor) in memory while chat turns land in the ``.md`` one by
one, and the state file is written ONCE, atomically, at the end of the batch:

  * outcome written, cursor write fails (or the process dies mid-batch) -> the next tick
    re-reads from the last durable cursor and every replay is a no-op: the store's
    ``source#seq`` gate refuses the chat turn a second time, and quarantine/gap records
    are keyed dicts — re-recording the same event rewrites the same key. Never two turns,
    never two records.
  * an append that FAILS stops the batch at that seq: the cursor stays behind it, the
    error is surfaced, and the SAME seq is retried in order next tick. Skipping it and
    continuing would diverge the durable order from the seq order and retry the failed
    turn out from under its successors.

THE SIZE CAP IS NOT A DEAD END — IT IS A QUEUE. A chat at ``_APPEND_SIZE_CAP`` cannot
accept the turn, so ``skipped: size_cap`` is not a transcript outcome; but failing closed
behind it only relocated the loss (the ledger's retention cap keeps moving while the
cursor is pinned, and nothing existed to retry into). The turn therefore goes to the
session's durable OVERFLOW QUEUE — full text, original ``submitted_at`` — and the cursor
advances past it honestly, because the outcome IS durable, just not yet in the
transcript. Later events are neither blocked nor lost. On every tick the drain runs
before the new events: oldest-first, through ``append_user_message`` (so the
``source#seq`` gate makes a crash-replayed drain a no-op), stopping only while the chat
is still full. When the chat can hold turns again — the operator rotated or deleted the
full file, so ``chat_for_pane`` recreates it for the SAME session instance (and the
store's dedup cache is invalidated with the file, so a replay can never be refused by a
turn the fresh file does not hold) — the queue inserts there, each heading stamped when
the turn was SAID, and one logical conversation survives the rollover. The queue is never
capped, never truncated, and never deleted while non-empty: it is the turn's only home
until then, and losing it would be the silent drop this module exists to prevent.

THE QUEUE IS AN APPEND-ONLY SIDECAR, NOT PART OF THE STATE JSON. The first design held
cursor + queue + records in one rewritten JSON per session instance, and three defects
shared that one root: one corrupt field (a junk cursor) discarded the whole file —
queue included; the whole queue was rewritten and fsynced on every dirty tick (O(n^2):
2.42 GiB written to hold 2.46 MB, 1170 ms per persist at 50k queued, on the shared
archiver worker); and a queue whose session ended had no path back (the drain ran only
for a live pane, the prune refused to delete a non-empty file — orphaned forever).
``<sid>__<started_at>.overflow.jsonl`` answers all three structurally:

  * its fate is its own — cursor-state corruption cannot touch it, and one bad JSONL
    line (a torn tail, disk rot) is skipped while the rest of the queue loads fine;
  * a queue entry or a retirement tombstone costs one O(record) append + fsync, never a
    rewrite of the queue — and the main state JSON (cursor + capped quarantine/gaps) is
    permanently tiny, so its per-tick atomic rewrite is permanently cheap;
  * the first record is the pane identity, so a DEAD session's queue is self-describing:
    the hourly housekeeping drains it into its chat whenever that chat still exists
    (``lookup_chat_id`` — a chat the operator deleted is never resurrected; a rotated
    one is exactly the case the queue exists for), and deletes the sidecar once the
    live queue is empty (compaction — the directory's bound).

The depth threshold (``_OVERFLOW_WARN_DEPTH``) is an operator-action alarm, never a
drop: a queue past it means "rotate the chat or raise the cap", said out loud once per
session per process.

THE SESSION INSTANCE IS RE-VALIDATED AT EVERY STEP THAT COULD RACE A RECYCLE. ``(sid,
session_started_at)`` is indivisible: the stamp from the FIRST ``input_log`` answer picks
the durable state, a corrective re-read must carry the SAME stamp, and the pane row's
``created_at`` must agree with it — or, if the row carries none, is FILLED from the
verified stamp rather than allowed to degrade the identity to a bare pane id (that
degradation is what let a recycled sid's genuine seq 1 die against the previous
instance's replay gate). Any other disagreement aborts the tick with zero writes and
zero cursor movement — a stalled tick heals on the next sweep; a turn written into the
WRONG session's chat (the two-chat-files defect, through the consumer's own door) does
not.

This module holds NO in-memory checkpoint. Every tick re-derives its position from the
durable state, so "the observatory restarted" and "another Tuesday tick" are the same code
path — the crash contract is not a special case, it is the only case. (The
``_instance_memo`` and the error-streak counters are a lookup hint and a logging cadence,
respectively — never consulted for correctness, never durable.)

MODIFIED ENTERS ARE CONSUMED, NOT INTERPRETED. A committed event may carry
``modified_enters: [offsets into text]`` — each newline that came from a MODIFIED Enter
(ESC CR, CSI-u ``13;<mods>u``, xterm ``27;<mods>;13~``, kitty bare ``13u``) rather than
from typed or pasted content (pty_terminal/ptyd/input_ledger.py, 9bfd03d). The default is
the near-universal TUI convention: a modified Enter is a newline WITHIN the message, and
the event is one turn whose text already holds that newline. The field flows to the
classifier (a per-CLI "this CLI SUBMITS on Alt-Enter" exception is its predicate's
business — and its problem: two turns from one event share one ``input_seq``, so that path
needs a sub-key like ``direct_terminal#7.0``/``#7.1``) and into the quarantine record for
audit. The exception is deliberately NOT implemented here: none of the eight CLIs has the
capture evidence to close it.

WHAT THIS MODULE DELIBERATELY DOES NOT DO:

  * It does not filter events by source (see the repair path above).
  * It does not touch the screen-derived ``direct_terminal`` lane in ``store.sync_messages``
    (armed per CLI by ``CHAT_HISTORY_DIRECT_TERMINAL_KINDS``). The two run alongside; the
    ordinal reconciliation in the store aligns the screen echo onto the turn this consumer
    already wrote (the consumer runs FIRST in the archiver tick), and retiring that lane is
    a later card.
  * It is not a writer of anything but user turns and its own session state, and the user
    turns all go through ``store.append_user_message`` — the one store surface, with its
    lock, its size cap and its replay gate. State files go through the store's atomic
    JSON primitive under the store's root. Nothing here builds a path of its own.

Single-writer discipline: ``consume_panes`` runs on the archiver loop's single worker
thread, so each session's state file has exactly one writer. The send route may append
SENDBOX turns concurrently; the store's ``_LOCK`` and the ``source#seq`` gate make that
safe, and the seq in each heading keeps the true order recoverable (the documented known
limit: a route append and a consumer repair can interleave).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime

from chat_history import ingress
from chat_history import store
from chat_history import timekeeper
from observatory import config
from observatory import ptyd_client
from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)

log = logging.getLogger("agent_observatory")

#: Classification verdicts (the injected predicate's codomain). ``mixed`` is NOT here:
#: it is a fact of the ledger event, not a verdict.
CHAT = "chat"
CONTROL = "control"
NOT_CHAT = "not_chat"

#: The durable cursor/audit directory, under the store's own root (chat files are matched
#: by ``*.md`` globs only, so a JSON subdirectory is invisible to chat enumeration).
_STATE_DIR = "_ledger_consumer"

#: Audit-trail bounds. The CURSOR and the OVERFLOW QUEUE are correctness; quarantine and
#: gap records are diagnostics, so they are capped rather than allowed to grow without
#: bound over a long session. Pruning drops the oldest entries (lowest seq / lowest
#: cursor position). The overflow queue is deliberately UNcapped and UNtruncated: it is
#: the turn's only durable home until the chat can hold it (see the module docstring).
_QUARANTINE_CAP = 500
_GAP_CAP = 50
#: A quarantined text is kept whole up to this size; past it the record carries the head
#: and a ``truncated`` flag (a bracketed paste can be arbitrarily large). Overflow turns
#: are NEVER truncated — they are the transcript's pending content, not diagnostics.
_TEXT_CAP = 2000

#: ``sid -> session_started_at``: WHICH instance each sid currently is, remembered across
#: ticks so the durable state file can be read directly by name — a per-tick glob of the
#: state directory costs a full directory scan per pane per sweep and grows with its age.
#: This is a lookup hint, NEVER a checkpoint: a wrong or absent entry is caught by the
#: session-instance validation below exactly as a recycled sid is, and costs at most one
#: corrective read. All checkpoint authority stays in the durable files.
_instance_memo: dict = {}

#: ``sid -> consecutive failing tick count``: the stall surface's memory. Operational
#: state only (logging cadence), deliberately not durable.
_error_streaks: dict = {}
#: ``sid -> last error text`` for the operator surface (same lifetime as the streak).
_error_last: dict = {}

#: Housekeeping (state-file pruning + sidecar compaction/orphan drain): runs at most once
#: an hour, and only with POSITIVE live evidence (see _housekeeping). Initialised to the
#: process start so the first pass is an hour after boot — never the first sweep of a
#: fresh process, which is exactly when ptyd is least reachable and a liveness
#: misreading is most expensive.
_STATE_PRUNE_AFTER_S = 7 * 86400
_last_prune_at = time.time()

#: The overflow queue's own file — an APPEND-ONLY JSONL sidecar per session instance
#: (``<sid>__<started_at>.overflow.jsonl``), never the main state JSON. The single-file
#: design (cursor + queue + records in one rewritten JSON) made the queue share fate
#: with the cursor (one corrupt field discarded it), cost a full rewrite+fsync of the
#: whole queue per dirty tick (O(n^2): 2.42 GiB written to hold 2.46 MB), and had no
#: place to drain from once its session ended. Records: ``{"op": "pane"}`` (the pane
#: identity, first line — makes the file self-describing so a dead session's queue can
#: still find its chat), ``{"op": "queue", ...}`` (one full-text turn), ``{"op":
#: "drained", "key"}`` (a retirement tombstone). Duplicate lines are deduped by key at
#: load (crash-replay is last-wins); a torn or corrupt line never costs the others; the
#: file is deleted once its live queue empties.
_OVERFLOW_SUFFIX = ".overflow.jsonl"
#: A depth that demands OPERATOR ACTION, never a drop. A queue past it means the chat has
#: been full for a long time; the only cures are rotation or a bigger cap, and both are
#: the operator's call. Warned once per session instance per process (rate-limited, not
#: silenced) — dropping or truncating turns to stay under a number is the loss this
#: module exists to prevent.
_OVERFLOW_WARN_DEPTH = 1000
_overflow_warned: set = set()

#: sid -> last_activity, for the consumer's IDLE PRE-GATE (item 9). Reaped with the
#: rest of the process-local state, because adding an unbounded dict to fix a load bug while item 6
#: was closing unbounded dicts would be an odd way to spend a pass.
_activity_memo: dict = {}


# --- the shipped conservative default predicate -------------------------------
#
# Convict on SHAPE, CLI-agnostically, and only where every supported CLI agrees the shape
# is control traffic rather than conversation:
#
#   * a leading ``/`` — the command menu in all eight CLIs (``/model``, ``/help``, …);
#   * a leading ``!`` — the shell-escape (claude's bash mode; a shell command, not a turn).
#
# Those are CONTROL. A bare approval/menu token — ``y``/``n``/``yes``/``no``/a single digit
# — is NOT confidently anything: an approval answer at a permission prompt, a menu choice,
# or a one-word message to the model. It is rejected as NOT_CHAT (quarantined on doubt),
# never claimed as a known control. Everything conversation-shaped is accepted. The
# failure direction and the per-CLI follow-up are stated in the module docstring.

_COMMAND_RE = re.compile(r"^[/!]")
_APPROVAL_RE = re.compile(r"^(?:y|n|yes|no|[1-9])$", re.IGNORECASE)


def default_classify(event, pane_ctx) -> str:
    """The CLI-agnostic conservative predicate: ``(event, pane_ctx) -> verdict``.

    ``event`` is one ledger event (``text`` already stripped by the ledger's submit rule,
    ``modified_enters`` present when the terminal encoded a modified Enter); ``pane_ctx``
    carries ``pane_id`` / ``runtime`` / ``command`` / ``cwd`` / ``session_started_at`` for
    predicates that need them (the default does not — it exists so a per-CLI dispatcher
    can be injected later with no signature change).
    """
    text = str((event or {}).get("text") or "").strip()
    if not text:
        return NOT_CHAT
    if _COMMAND_RE.match(text):
        return CONTROL
    if _APPROVAL_RE.match(text):
        return NOT_CHAT
    return CHAT


# --- durable session state ------------------------------------------------------

_FNAME_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _fname_part(value) -> str:
    """One path component for the state filename (sid is hex, started_at an epoch float —
    this is for defensive safety only, and ``_safe`` still asserts containment)."""
    return _FNAME_SAFE_RE.sub("_", str(value or "")).strip("_") or "unknown"


def _state_path(sid: str, started_at):
    return store._safe(_STATE_DIR, f"{_fname_part(sid)}__{_fname_part(started_at)}.json")


def _fresh_state(sid: str, started_at) -> dict:
    return {"session_id": sid, "session_started_at": str(started_at),
            "cursor": 0, "gaps": {}, "quarantine": {}}


def _read_state_file(path) -> "dict | None":
    """Parse one state file into the in-memory shape, or None when it is unusable.

    A wholly unreadable file is a LOST CHECKPOINT, not a disaster (the caller falls back
    to a fresh state and the full re-read replays idempotently) — but it is also NEVER
    overwritten blindly: the persist path preserves it as ``<name>.corrupt.bak`` first.

    Fields are salvaged INDEPENDENTLY: a cursor that will not parse costs a replay from
    seq 0 (idempotent — the ``source#seq`` gate refuses the durable turns, the keyed
    records rewrite themselves), and it must never cost the records beside it. The old
    shape returned None on any bad field, so junk in ONE field discarded the whole file
    — including a perfectly readable overflow dict, which is a queue's worth of human
    turns lost to a formatting error.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:                                                # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    try:
        data["cursor"] = int(data.get("cursor") or 0)
    except (TypeError, ValueError):
        data["cursor"] = 0
        data["_salvaged_cursor"] = True
    for key in ("quarantine", "gaps", "overflow"):
        if not isinstance(data.get(key), dict):
            data[key] = {}
    return data


def _load_state(sid: str, started_at) -> dict:
    """The durable state for THIS session instance (fresh when none/unreadable)."""
    state = _read_state_file(_state_path(sid, started_at))
    if state is None:
        return _fresh_state(sid, started_at)
    if str(state.get("session_started_at")) != str(started_at):
        return _fresh_state(sid, started_at)     # the file on that path is not this instance
    return state


def _prune(records: dict, cap: int, *, key_of) -> None:
    """Bound an audit dict to its newest ``cap`` entries (records are diagnostics)."""
    while len(records) > cap:
        records.pop(min(records, key=key_of), None)


#: EVERY process-local structure this module keeps, enumerated once. Two things read it: the reaper
#: below, and the test suite's per-test reset. Adding a fifth cache without adding it here is how
#: the fourth one escaped test isolation — an audit saw a real-ptyd paste test fail 1 run in 3 and
#: had to go looking for whether `_activity_memo` leaked across tests, because nothing cleared it.
_PROCESS_LOCAL_DICTS = ("_instance_memo", "_error_streaks", "_error_last", "_activity_memo")


def reset_process_state() -> None:
    """Drop ALL process-local state. For tests; production reaps by liveness instead."""
    for name in _PROCESS_LOCAL_DICTS:
        globals()[name].clear()
    _overflow_warned.clear()
    _aggregate_streak[0], _aggregate_streak[1] = 0, ""


def _reap_process_state(live: set) -> None:
    """Drop process-local state for sessions that are gone (item 6).

    ``_instance_memo``, ``_error_streaks``, ``_error_last`` and ``_overflow_warned`` are keyed by
    session id and NOTHING removed from them. A long-lived observatory accumulates one entry per
    pane it has ever seen — small individually, unbounded over an uptime measured in weeks.

    Reaped HERE because this is the one place that holds POSITIVE liveness evidence.
    ``_housekeeping`` has already refused to proceed when ``list_sessions_checked`` returns None,
    so ``live`` is never the empty set produced by an unreachable ptyd — the failure mode that once
    deleted a live pane's 4,171-deep checkpoint. Reaping on an unchecked pane list would resurrect
    exactly that bug in a quieter form: losing an instance memo silently re-detects a session start
    and re-walks its ledger.

    ``_overflow_warned`` holds ``(sid, started_at)`` pairs, so it is reaped on the first element —
    a rotated session keeps warning-suppression for its live instance and loses it for the dead one.
    """
    for memo in (globals()[n] for n in _PROCESS_LOCAL_DICTS):
        for sid in [k for k in memo if _fname_part(k) not in live]:
            memo.pop(sid, None)
    for key in [k for k in _overflow_warned if _fname_part(k[0]) not in live]:
        _overflow_warned.discard(key)


def _housekeeping() -> None:
    """Hourly, and only with POSITIVE live evidence: prune dead state files, compact
    emptied sidecars, and drain ORPHANED queues.

    Liveness comes from ``ptyd_client.list_sessions_checked`` — never from the unchecked
    pane list, which swallows every error into ``[]`` and reads an unreachable ptyd as
    "nothing is alive" (an audit deleted a live pane's 4 171-deep checkpoint through
    exactly that path). When the checked list is unavailable this function does NOTHING:
    no deletion, no orphan drain, nothing.

    Part 1 — the state JSONs: a file is removed only when ALL of these hold:

      * its session is not in the checked live list;
      * it is READABLE (a state file that cannot be parsed may still hold everything
        that matters — it is kept, never deleted blind);
      * no overflow sidecar exists beside it (a queued turn may live there);
      * its mtime is older than ``_STATE_PRUNE_AFTER_S`` (the pane registry's floor).

    Part 2 — the sidecars: an emptied live queue means its turns are all in the
    transcript, so the file is deleted (compaction — the directory's bound). A queue
    whose session is GONE (ended, or ptyd restarted) is an ORPHAN: it is drained here,
    into its chat — but only when that chat still exists (``lookup_chat_id``): a chat
    the operator deleted is never resurrected, while a ROTATED one (the registry entry
    survives, the file is recreated on append) is exactly the case the queue exists
    for. A sidecar that cannot be read, or whose queue cannot yet drain, is kept as-is.
    """
    global _last_prune_at
    now = time.time()
    if now - _last_prune_at < 3600:
        return
    sessions = ptyd_client.list_sessions_checked()
    if sessions is None:
        return                                   # no positive evidence: touch nothing
    _last_prune_at = now
    live = {_fname_part(s.get("id")) for s in sessions if s.get("id")}
    _reap_process_state(live)
    try:
        state_files = list(store._safe(_STATE_DIR).glob("*__*.json"))
        sidecars = list(store._safe(_STATE_DIR).glob(f"*__*{_OVERFLOW_SUFFIX}"))
    except Exception:                                                # noqa: BLE001
        return
    for path in state_files:
        try:
            if path.name.rsplit("__", 1)[0] in live:
                continue
            if now - path.stat().st_mtime < _STATE_PRUNE_AFTER_S:
                continue
            if _read_state_file(path) is None:
                continue                               # never delete what we cannot read
            if path.with_name(path.name[:-len(".json")] + _OVERFLOW_SUFFIX).exists():
                continue                                   # a queue may live beside it
            path.unlink()
            log.info("ledger consumer: pruned state file %s (session gone, nothing "
                     "queued, aged out)", path.name)
        except Exception:                                                # noqa: BLE001
            continue
    for path in sidecars:
        try:
            loaded = _overflow_load(path)
            if loaded is None:
                continue                               # unreadable: keep, retry next hour
            live_q = _overflow_live(loaded)
            if not live_q:
                path.unlink()                          # fully drained earlier: compact
                log.info("ledger consumer: compacted emptied overflow sidecar %s",
                         path.name)
                continue
            pane_kind = str((loaded.get("pane") or {}).get("agent_kind") or "").strip().lower()
            served = pane_kind in {str(k).strip().lower()
                                   for k in getattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ())}
            if path.name.rsplit("__", 1)[0] in live and served:
                continue                                   # the live tick drains it
                # ...but ONLY for a kind the live tick actually serves. `consume_panes` is gated to
                # CHAT_HISTORY_ARCHIVE_KINDS, so a shell pane's queue was skipped here as "live"
                # and skipped there as "not my kind" — recovered only once the session ended and
                # the hourly housekeeping came round. The turn was not lost; it was invisible for
                # as long as the pane stayed open, which for a shell pane can be days.
            pane = loaded.get("pane")
            if not isinstance(pane, dict) or not pane.get("pane_id"):
                continue                                   # no identity: keep forever
            if store.lookup_chat_id(pane) is None:
                continue                     # the operator deleted the chat: keep, never
                                             # resurrect it; the queue outlives the file
            rep = {"pane_id": pane["pane_id"], "appended": 0, "replayed": 0,
                   "quarantined": 0, "dropped": 0, "overflowed": 0, "drained": 0,
                   "overflow_retired": 0, "gap": 0, "error": None}
            stamp = pane.get("created_at") or pane.get("process_start_time")
            status = _drain_sidecar(pane["pane_id"], stamp, pane, rep)
            rep["overflow_pending"] = status != "clear"
            if rep["drained"]:
                log.info("ledger consumer: drained %d orphaned queued turn(s) for "
                         "session %s into its chat (queue %s)", rep["drained"],
                         pane["pane_id"], "empty" if status == "clear" else "continues")
            elif status == "full":
                log.warning("ledger consumer: orphaned overflow queue for session %s "
                            "still cannot drain — its chat is at the size cap; rotate "
                            "it to recover %d queued turn(s)", pane["pane_id"],
                            len(live_q))
        except Exception:                                                # noqa: BLE001
            continue


def _record_quarantine(state: dict, event: dict, reason: str, *, classifier: str) -> None:
    """Record one processed-but-not-a-chat-turn event, keyed so a replay rewrites the
    SAME record (the crash contract: a replayed quarantine never becomes two records)."""
    key = f"{event.get('source') or ''}#{int(event.get('seq') or 0)}"
    records = state["quarantine"]
    if key in records:
        return
    text = str(event.get("text") or "")
    rec = {"seq": int(event.get("seq") or 0), "source": str(event.get("source") or ""),
           "reason": reason, "classifier": classifier,
           "text": text[:_TEXT_CAP], "truncated": len(text) > _TEXT_CAP,
           "submitted_at": event.get("at"),
           "when": timekeeper.now_local_iso()}
    if event.get("modified_enters"):
        rec["modified_enters"] = list(event["modified_enters"])
    records[key] = rec
    _prune_quarantine(state, records)


def _prune_quarantine(state: dict, records: dict) -> None:
    """Bound the quarantine dict — and REPORT what falls off it.

    A quarantined turn was deliberately NOT appended to the transcript, and the cursor has already
    advanced past it, so nothing will re-read it from the ledger. The quarantine record is the only
    place it exists. Plain eviction therefore put a turn in NEITHER the transcript nor any durable
    record, silently: the dict simply got shorter. Reproduced at 600 quarantines against a cap of
    500 — seq 1..100 gone with nothing to say so.

    The eviction still happens. Keeping every quarantined turn forever is how a diagnostic becomes
    the leak it was capped to prevent, and the alternative — evicting the NEWEST instead — discards
    the turns most likely to still be readable from ptyd's own ledger, which is worse.

    What changes is that the loss is now stated, in the same shape ``_record_gap`` uses for a
    retention hole: one record, updated rather than accumulated, carrying how many went and the seq
    range they covered. The TEXT is not preserved — that is what the cap is for — so this records
    that a turn existed and was dropped, not what it said. An operator can tell the difference
    between a quiet quarantine and a hundred discarded ones, which they could not before.
    """
    evicted = []
    while len(records) > _QUARANTINE_CAP:
        key = min(records, key=lambda k: records[k].get("seq", 0))
        gone = records.pop(key, None)
        if gone:
            evicted.append(int(gone.get("seq") or 0))
    if not evicted:
        return
    note = state.setdefault("quarantine_evicted", {})
    was = int(note.get("count") or 0)
    note["count"] = was + len(evicted)
    note["lowest_seq"] = min([note["lowest_seq"]] + evicted) if note.get("lowest_seq") else min(evicted)
    note["highest_seq"] = max([note.get("highest_seq") or 0] + evicted)
    note["when"] = timekeeper.now_local_iso()
    # THROTTLED, because this runs once per quarantined turn once the cap is reached. Logging every
    # eviction is the same defect item 8 closed one file over — I wrote it again here and the first
    # run printed a hundred identical lines. First occurrence, then every hundredth; the durable
    # record above carries the running total either way.
    if was == 0 or note["count"] // 100 != was // 100:
        log.warning("ledger consumer: quarantine cap reached — %d turn(s) discarded so far "
                    "(seq %s..%s); they are in neither the transcript nor any record of their "
                    "text", note["count"], note["lowest_seq"], note["highest_seq"])


def _record_gap(state: dict, *, after: int, gap: int, body: dict) -> None:
    """Persist a retention gap, deduped by cursor position: re-reading the same gap after
    a restart rewrites the SAME record instead of adding one per sighting. A record that
    already exists is UPDATED when the loss has grown — a stalled cursor (a persist
    failure loop, an unreachable store) keeps the same ``after`` while retention eats
    further ahead, and a record frozen at its first magnitude would understate it."""
    records = state["gaps"]
    key = str(after)
    old = records.get(key)
    if old is not None and int(old.get("lost") or 0) >= gap:
        return
    records[key] = {"after": after, "lost": gap, "evicted_upto": after + gap,
                    "first_seq": body.get("first_seq"),
                    "when": timekeeper.now_local_iso()}
    _prune(records, _GAP_CAP, key_of=lambda k: records[k].get("after", 0))


# --- the overflow queue: an append-only sidecar -----------------------------------

def _overflow_path(sid: str, started_at):
    return store._safe(_STATE_DIR,
                       f"{_fname_part(sid)}__{_fname_part(started_at)}{_OVERFLOW_SUFFIX}")


def _overflow_append(path, record: dict) -> None:
    """Append one JSON line to the sidecar and fsync it. O(record), never a rewrite of
    the queue — this is what removes the O(n^2) persist of the single-file design. The
    caller treats any OSError as "the outcome is NOT durable" (the cursor must not move
    for a queue entry, the retirement must not be acknowledged for a tombstone)."""
    data = (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def _overflow_load(path) -> "dict | None":
    """Read one sidecar into ``{pane, entries, drained}`` — or ``{}``-fresh when absent,
    or ``None`` when the FILE itself cannot be read (the caller keeps it and tries again
    next time; it is never deleted and never drained blind).

    Line-level durability is the point of the JSONL shape: a corrupt line (partial
    write, disk rot) is skipped with a warning and costs nothing else — the torn tail a
    crash leaves is never fatal, and a bad line never discards the queue the way one bad
    cursor field used to discard it inside the single JSON. Queue entries dedupe by
    ``source#seq`` LAST-WINS, so a crash-replayed ``_record_overflow`` that appended its
    line twice is still one queued turn.
    """
    if not path.exists():
        return {"pane": None, "entries": {}, "drained": set()}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    out = {"pane": None, "entries": {}, "drained": set()}
    bad = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(rec, dict):
            bad += 1
            continue
        op = rec.get("op")
        if op == "pane":
            out["pane"] = rec.get("pane")
        elif op == "queue":
            key = f"{rec.get('source') or ''}#{int(rec.get('seq') or 0)}"
            out["entries"][key] = rec
        elif op == "drained":
            out["drained"].add(str(rec.get("key") or ""))
        else:
            bad += 1
    if bad:
        log.warning("ledger consumer: overflow sidecar %s had %d unreadable line(s) — "
                    "skipped, the rest of the queue is intact", path.name, bad)
    return out


def _overflow_live(loaded: dict) -> list:
    """The queued-not-yet-drained entries, oldest seq first (entries minus tombstones)."""
    entries, drained = loaded.get("entries") or {}, loaded.get("drained") or set()
    return [entries[k] for k in sorted(entries, key=lambda k: entries[k].get("seq", 0))
            if k not in drained]


def _record_overflow(sid: str, started_at, pane: dict, event: dict) -> None:
    """Queue one chat-verdict turn the full chat refused. FULL TEXT, one append — no cap,
    no truncation, no rewrite of what is already there. RAISES OSError on failure: the
    caller then treats the event as NOT durable and does not advance the cursor. The
    ``pane`` record goes first whenever the file is created, so a dead session's queue
    can find its chat without any other state surviving."""
    path = _overflow_path(sid, started_at)
    if not path.exists():
        _overflow_append(path, {"op": "pane", "pane": pane})
    rec = {"op": "queue", "seq": int(event.get("seq") or 0),
           "source": str(event.get("source") or ""),
           "text": str(event.get("text") or ""), "submitted_at": event.get("at")}
    if event.get("modified_enters"):
        rec["modified_enters"] = list(event["modified_enters"])
    _overflow_append(path, rec)


def queue_refused_turn(pane: dict, event: dict, started_at) -> bool:
    """Queue a turn the chat REFUSED, for any pane — including kinds this consumer never ticks.

    THE CARD'S ITEM 3, and I declined it last pass on a premise that was wrong. I argued a queue
    written for a shell pane would never be reaped because ``consume_panes`` is gated to
    ``CHAT_HISTORY_ARCHIVE_KINDS``. That gate is real, but the drain that matters is not it:
    ``_housekeeping`` iterates SIDECAR FILES, not panes, and has no kind gate at all — it skips a
    file whose session is still live and drains the rest whenever ``lookup_chat_id`` resolves. A
    shell pane has a chat, so it resolves, and the turn IS recovered.

    ``started_at`` is accepted for symmetry with the consumer's own call sites and is NOT used to
    name the file: the path comes from the pane record, by the same expression the drain uses.

    Returns True when the turn is durably queued. Never raises: a rescue that breaks the send it
    was rescuing is worse than the refusal it exists to answer.
    """
    sid = str((pane or {}).get("pane_id") or (pane or {}).get("addr") or "").strip()
    if not sid or not isinstance(event, dict):
        return False
    try:
        # THE PATH IS DERIVED EXACTLY AS THE DRAIN DERIVES IT. The orphan drain does not remember
        # where it found a queue — it RECOMPUTES the path from
        # `pane["created_at"] or pane["process_start_time"]`. Writing under any other stamp leaves
        # a file the drain looks straight past: that is the leak I wrongly predicted last pass,
        # arriving through a different door.
        #
        # AND THE PANE RECORD IS STORED UNTOUCHED. My first fix added `created_at` to it when it
        # was missing, which looked harmless and was not: `store._identity_key` keys on exactly
        # that field, so adding it moved the record to a DIFFERENT session identity,
        # `lookup_chat_id` stopped resolving, and the drain refused the queue as belonging to a
        # deleted chat. The pane a caller hands us is the pane the chat was registered under.
        # NO FALLBACK. The expression must be IDENTICAL to the drain's, including when it yields
        # None: a pane with no stamp writes `<sid>__None` and the drain recomputes `<sid>__None`,
        # so they still meet. Substituting `started_at` when the pane has no stamp looks like
        # defensive coding and is exactly how the two sides stopped agreeing — my first two
        # attempts at this each broke the invariant in a different direction.
        stamp = pane.get("created_at") or pane.get("process_start_time")
        _record_overflow(sid, stamp, dict(pane), event)
        return True
    except Exception:  # noqa: BLE001
        return False


def _migrate_overflow_dict(sid: str, started_at, pane: dict, old: dict) -> None:
    """Move a pre-sidecar state file's ``overflow`` dict into the sidecar (one-time).
    RAISES OSError — the caller then keeps the dict where it is (still durable) and
    retries next tick; the dict is only cleared after the sidecar holds every entry."""
    if not old:
        return
    for key in sorted(old, key=lambda k: (old[k] or {}).get("seq", 0)):
        rec = old[key] or {}
        _record_overflow(sid, started_at, pane,
                         {"seq": rec.get("seq"), "source": rec.get("source"),
                          "text": rec.get("text"), "at": rec.get("submitted_at"),
                          "modified_enters": rec.get("modified_enters")})
    log.info("ledger consumer: migrated %d pre-sidecar overflow entr%s for pane %s into "
             "the append-only sidecar", len(old), "y" if len(old) == 1 else "ies", sid)


def _submitted_when(value):
    """Local ``datetime`` for one ledger epoch, or ``None`` for the write-time fallback.

    Main-ledger writes and overflow drains must interpret their submit clock identically. Keep
    the conversion deliberately defensive: historical/malformed values never raise into the
    consumer and ``None`` preserves the store's established ``now_local()`` behaviour.
    ``OverflowError`` covers the out-of-range/non-finite epochs ``fromtimestamp`` refuses
    (``1e20``, ``inf`` — ``json`` reads a bare ``Infinity``) — those fall back to write time
    exactly like a missing value, never wedge the pane's cursor on the same event forever.
    """
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value)).astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _drain_sidecar(sid: str, started_at, pane: dict, rep: dict) -> str:
    """Try to insert every queued turn into the transcript, oldest seq first.

    The insertion and its retirement are SEPARATE durable operations, and both are
    crash-safe: the turn lands through ``store.append_user_message`` (whose
    ``source#seq`` gate makes a replayed insertion a no-op), then a tombstone line is
    appended (fsync). A crash between them replays the insertion as ``replayed_seq``
    and re-appends the tombstone — never two turns, never a lost retirement. A drained
    turn's heading carries its original ``submitted_at``, never the drain time. Once
    the live queue is empty the sidecar is deleted (its content then lives in the
    transcript), which is also what bounds the directory.

    Returns the queue's disposition, which the batch ordering depends on:

      * ``"clear"``  — the queue is empty; the batch proceeds normally;
      * ``"full"``   — stopped at a ``size_cap`` refusal: the chat still cannot hold
        turns, so the queue waits and the batch proceeds (new events overflow in seq
        order BEHIND the queue, which is where they belong);
      * ``"failed"`` — an exception, a hard refusal, or a tombstone that would not
        write: the batch must STOP here rather than let newer turns overtake the failed
        one in the durable file. The queue and the unprocessed events retry next tick.
    """
    path = _overflow_path(sid, started_at)
    loaded = _overflow_load(path)
    if loaded is None:
        rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
            "overflow sidecar unreadable"
        return "failed"
    live = _overflow_live(loaded)
    if len(live) >= _OVERFLOW_WARN_DEPTH and (sid, str(started_at)) not in _overflow_warned:
        _overflow_warned.add((sid, str(started_at)))
        log.warning("ledger consumer: pane %s has %d turns queued at the chat size cap — "
                    "OPERATOR ACTION required (rotate or raise the cap) to let them "
                    "drain; nothing is lost meanwhile", sid, len(live))
    for rec in live:
        key = f"{rec.get('source') or ''}#{int(rec.get('seq') or 0)}"
        when = _submitted_when(rec.get("submitted_at"))
        try:
            res = store.append_user_message(pane, str(rec.get("text") or ""), now=when,
                                            source=rec.get("source"),
                                            input_seq=rec.get("seq"),
                                            session_started_at=started_at)
        except Exception as exc:  # noqa: BLE001 — keep the queue, retry next tick
            rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
                f"overflow drain raised at seq {rec.get('seq')}: {exc}"
            log.warning("ledger consumer: pane %s overflow drain raised at seq %s (%s) — "
                        "the batch stops here so no newer turn overtakes the failed one",
                        sid, rec.get("seq"), exc)
            return "failed"
        if res.get("ok") and (res.get("appended") or res.get("skipped") == "replayed_seq"):
            if res.get("appended"):
                rep["drained"] += 1
            try:
                _overflow_append(path, {"op": "drained", "key": key})
            except OSError as exc:
                rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
                    f"overflow tombstone append failed at seq {rec.get('seq')}: {exc}"
                log.warning("ledger consumer: pane %s overflow tombstone for seq %s "
                            "failed (%s) — the batch stops here; the turn is durable in "
                            "the transcript and its replay is a no-op", sid,
                            rec.get("seq"), exc)
                return "failed"
            rep["overflow_retired"] += 1
            continue
        if res.get("ok") and res.get("skipped") == "size_cap":
            return "full"                              # still full — the queue waits
        rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
            f"overflow drain refused at seq {rec.get('seq')}: {res!r}"
        log.warning("ledger consumer: pane %s overflow drain refused at seq %s (%s) — "
                    "the batch stops here so no newer turn overtakes the failed one",
                    sid, rec.get("seq"), res)
        return "failed"
    # The queue emptied: the sidecar's content now lives in the transcript, and deleting
    # it is also the directory bound. A failed delete costs one stale file, nothing else
    # — the next load reads it as an empty live queue and tries again.
    try:
        path.unlink()
    except OSError:
        pass
    return "clear"


def _pane_from_row(row: dict) -> dict:
    """The store's pane-identity dict, built from the archiver's own live-pane row.

    Same shape ``store.resolve_pane`` mints (``pane_id|pid|start`` identity key), built
    from the row already in hand — the data is the same ptyd session row ``resolve_pane``
    would re-fetch, so the chat this lands in is the chat the send route writes to.
    """
    sid = str(row.get("pane_id") or row.get("addr") or "").strip()
    return {
        "pane_id": sid,
        "addr": sid,
        "pid": row.get("pid"),
        "created_at": row.get("created_at"),
        "process_start_time": row.get("created_at"),
        "runtime": str(row.get("agent_kind") or "").strip().lower(),
        "command": row.get("command") or "",
        "cwd": row.get("cwd"),
    }


def _note_error(sid: str, message: str) -> None:
    """The stall surface: a failing pane is named, counted, and rate-limited.

    Without this, "one racy tick" and "recorded nothing for six hours" printed the same
    line (or, at one aggregate warning per sweep, ~32k unnamed lines a day). The first
    consecutive failure logs at WARNING with the pane and the reason; every 100th
    consecutive failure (~13 min at the default sweep cadence) logs the running count;
    recovery logs at INFO. In-memory only — cadence state, never a checkpoint.
    """
    streak = _error_streaks.get(sid, 0) + 1
    _error_streaks[sid] = streak
    _error_last[sid] = str(message or "")
    if streak == 1 or streak % 100 == 0:
        log.warning("ledger consumer: pane %s tick FAILED (%d consecutive): %s",
                    sid, streak, message)


#: Streak state for the AGGREGATE sweep warning (item 8). The per-pane line has been throttled
#: since it was written — first occurrence, then every hundredth — and this one never was: it fired
#: on every sweep while `gaps or errors` held, roughly 10,800 lines a day, and this run made the
#: line longer by adding `error_details`.
_aggregate_streak = [0, ""]


def aggregate_notice(consumed: dict):
    """``(level, payload)`` for the sweep's one-line summary, or ``None`` to stay quiet.

    THROTTLED ON THE SIGNATURE, NOT THE CLOCK. A time-based throttle hides a CHANGED problem for
    the rest of its window; keying on which panes are failing means a pane ENTERING the set always
    logs, while an unchanged condition repeats only every hundredth sweep.

    AND THE INCIDENT ENDS OUT LOUD. An earlier version reset silently when the condition cleared,
    so an operator saw an incident begin and never saw it end — while the per-pane surface beside
    it has always logged recovery (``_note_ok``: "pane %s tick recovered after %d consecutive
    failure(s)", INFO, and named in its own docstring as one of the three things it emits). That is
    the exact transition an operator needs, and the aggregate was the half that went quiet. For an
    item whose subject is log hygiene, drifting there is not a rounding error.

    Returns the LEVEL as well as the payload so the recovery line is INFO and the failure line is
    WARNING, matching ``_note_ok``; returned rather than logged so both halves are testable without
    a caplog fixture.
    """
    failing = bool(consumed.get("gaps") or consumed.get("errors"))
    if not failing:
        streak, previous = _aggregate_streak[0], _aggregate_streak[1]
        _aggregate_streak[0] = 0
        _aggregate_streak[1] = ""
        if previous:
            return "info", {"recovered_after_sweeps": streak}
        return None
    signature = repr((sorted((consumed.get("error_details") or {}).items()),
                      consumed.get("gaps"), consumed.get("errors")))
    if signature != _aggregate_streak[1]:
        _aggregate_streak[0] = 1
        _aggregate_streak[1] = signature
        return "warning", consumed
    _aggregate_streak[0] += 1
    streak = _aggregate_streak[0]
    if streak % 100 == 0:
        return "warning", dict(consumed, repeated=streak)
    return None


def _note_ok(sid: str) -> None:
    streak = _error_streaks.pop(sid, 0)
    _error_last.pop(sid, None)
    if streak:
        log.info("ledger consumer: pane %s tick recovered after %d consecutive failure(s)",
                 sid, streak)


def _idle_since_last_tick(sid: str, row: dict) -> bool:
    """Has this pane produced nothing since the last tick? (item 9)

    ``consume_panes`` iterated EVERY pane and did a state read plus a loopback GET before it could
    learn the pane was idle. The screen sweep it is meant to replace already gates on ptyd's
    ``last_activity`` — its documented "idle-load fix" — so retiring the screen lane without this
    would remove the gated lane and leave the ungated one running.

    Gating is safe because ptyd bumps ``last_activity`` on BOTH input write paths: no turn can
    arrive without the clock moving. The card's two conditions are both here and both matter:

      * a MISSING ``last_activity`` falls through and ticks. Older ptyd builds do not send it, and
        a gate that treats absent as unchanged would silently stop consuming.
      * a pane with a QUEUED overflow turn is never skipped. The queue drains on a tick, and a
        drain is exactly the work that happens when nothing new is arriving — gating it out would
        strand a turn in the sidecar for as long as the pane stayed quiet.

    THE SECOND CONDITION IS ENFORCED BY ABSENCE, not by a flag here. ``consume_panes`` POPS the
    memo after any unfinished tick, so a pane with a queued turn has no entry to match against and
    falls through. An earlier version also carried an ``overflow_pending`` boolean in the memo and
    branched on it — but every write site passed the literal ``False``, so that branch was
    unreachable: a guard that reads as live and is not, which is how the next person concludes the
    case is handled twice and removes the half that works.

    Unlike the screen sweep, pane WIDTH and HEIGHT are not in the key: a resize re-wraps a screen
    and changes nothing about the input ledger.
    """
    activity = (row or {}).get("last_activity")
    if activity in (None, ""):
        return False
    remembered = _activity_memo.get(sid)
    if remembered is None:
        return False
    return remembered == str(activity)


def consume_pane(row: dict, *, classify=None) -> dict:
    """One consumer tick for ONE live pane row (``holo_terminal.list_panes_rich`` shape).

    Returns a per-pane report: ``{pane_id, appended, replayed, quarantined, dropped,
    overflowed, drained, gap, error}``. Never raises; a pane that cannot be read costs
    this tick, never a checkpoint. Every exit passes the stall surface, so a persistently
    failing pane is visible BY NAME instead of blending into a healthy aggregate.
    """
    sid = str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()
    try:
        rep = _consume_pane(row, classify=classify)
    except Exception as exc:  # noqa: BLE001 — the streak surface applies to crashes too
        rep = {"pane_id": sid, "appended": 0, "replayed": 0, "quarantined": 0,
               "dropped": 0, "overflowed": 0, "drained": 0, "overflow_retired": 0,
               "gap": 0,
               "error": f"tick raised: {exc}"}
    if not sid:
        return rep
    if rep["error"]:
        _note_error(sid, rep["error"])
    else:
        _note_ok(sid)
    return rep


def provider_hold_snapshot(row: dict, user_turns: list, *, consumer_ran: bool) -> dict:
    """Proof that this consumer durably covers one complete from-zero ledger snapshot.

    The provider coordinator needs the verdict to decide whether an unchanged unowned reply can
    become terminally parked, but must remain blind to ptyd's status/transport system.  This
    package owns both the input-log client and the durable cursor, so the proof belongs here.
    Any uncertainty returns ``complete: false``; absence or transport failure is never an empty
    complete ledger.
    """
    empty = {"complete": False, "seq": -1, "digest": ""}
    if not consumer_ran:
        return empty
    pane_id = str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()
    if not pane_id:
        return empty
    try:
        body = ptyd_client.input_log(pane_id, after=0)
        if not isinstance(body, dict) or int(body.get("gap") or 0) != 0 \
                or int(body.get("first_seq") or 0) > 1:
            return empty
        started_at = body.get("session_started_at")
        row_started = (row or {}).get("created_at")
        if started_at in (None, "") or (row_started not in (None, "")
                                           and str(row_started) != str(started_at)):
            return empty
        head = body.get("seq")
        if not isinstance(head, int) or isinstance(head, bool) or head < 0:
            return empty
        state = _load_state(pane_id, started_at)
        if int(state.get("cursor") or 0) < head:
            return empty
        # A cursor may honestly cover an event whose user turn is still waiting in the durable
        # overflow queue.  That turn can become a matching ledger-owned section after rotation,
        # so parking while it is queued would turn a recoverable hold into a permanent one.
        if state.get("overflow"):
            return empty
        overflow = _overflow_load(_overflow_path(pane_id, started_at))
        if overflow is None or _overflow_live(overflow):
            return empty
        durable = [{"text": str(turn.get("text") or ""),
                    "source": str(turn.get("source") or ""),
                    "input_seq": turn.get("input_seq")}
                   for turn in user_turns if isinstance(turn, dict)]
        material = {"seq": head, "events": body.get("events") or [], "users": durable}
        digest = hashlib.sha1(json.dumps(
            material, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=str).encode("utf-8", "replace")).hexdigest()
        return {"complete": True, "seq": head, "digest": digest}
    except Exception:  # noqa: BLE001 — an unprovable snapshot keeps the hold pending
        return empty


def _consume_pane(row: dict, *, classify=None) -> dict:
    classify = classify or default_classify
    classifier = getattr(classify, "__name__", None) or type(classify).__name__
    pane = _pane_from_row(row or {})
    sid = pane["pane_id"]
    rep = {"pane_id": sid, "appended": 0, "replayed": 0, "quarantined": 0,
           "dropped": 0, "overflowed": 0, "drained": 0, "overflow_retired": 0,
           "gap": 0, "error": None}
    if not sid:
        rep["error"] = "no pane identity"
        return rep

    # Position comes from the durable state alone. The memo says which instance this sid
    # was last tick — a lookup hint, never trusted (see _instance_memo); the ledger's
    # session_started_at decides, and the validation below enforces it.
    inst = _instance_memo.get(sid)
    state = _load_state(sid, inst) if inst is not None else None
    after = int(state.get("cursor") or 0) if state else 0
    body = ptyd_client.input_log(sid, after=after)
    if body is None:
        # The read itself cannot be trusted (down, gone, malformed). Skipping the TICK is
        # the safe response: the checkpoint did not move, so the next poll re-reads
        # exactly what this one could not. A pane that is closing lands here and is normal.
        rep["error"] = "input_log unreadable"
        return rep
    # (sid, session_started_at) is INDIVISIBLE: the stamp names the session instance every
    # cursor, quarantine record and chat turn belongs to, and it is re-validated at every
    # step that could have raced a recycle. Failing any of these checks aborts the tick
    # with ZERO writes and ZERO cursor movement — a stalled tick heals next sweep, a turn
    # written into the WRONG session's chat does not.
    stamp = body.get("session_started_at")
    if state is None or str(state.get("session_started_at")) != str(stamp):
        # Fresh instance — or a RECYCLED sid, which must never inherit the old instance's
        # cursor: reload keyed by the instance the ledger actually reports.
        state = _load_state(sid, stamp)
        cursor = int(state.get("cursor") or 0)
        if cursor != after:
            after = cursor
            corrected = ptyd_client.input_log(sid, after=after)
            if corrected is None:
                rep["error"] = "input_log unreadable"
                return rep
            if str(corrected.get("session_started_at")) != str(stamp):
                # The sid was recycled BETWEEN the two reads: the corrective answer belongs
                # to a third instance, and appending its events under `stamp` would cross
                # the boundary this whole design exists to hold.
                rep["error"] = (f"session instance changed mid-tick ({stamp!r} -> "
                                f"{corrected.get('session_started_at')!r}) — aborted with "
                                f"no writes")
                return rep
            body = corrected
    # The pane row must name the SAME instance the ledger does. A row fetched before a
    # recycle (stale created_at) would mint or join the OLD instance's chat — the two-chat
    # defect through the consumer's own door. Abort: the next sweep brings a fresh row.
    # A row that carries NO created_at cannot be validated, so it does not get to DEGRADE
    # the identity either: the verified ledger stamp fills it, which is exactly what
    # resolve_pane would have fetched. A bare pane_id identity is what let a recycled
    # sid's genuine seq 1 die against the previous instance's replay gate.
    row_created = (row or {}).get("created_at")
    if row_created is not None and str(row_created) != str(stamp):
        rep["error"] = (f"stale pane row (created_at={row_created!r}) names a different "
                        f"session instance than the ledger ({stamp!r}) — aborted with no "
                        f"writes")
        return rep
    if row_created is None:
        pane["created_at"] = stamp
        pane["process_start_time"] = stamp
    started_at = stamp
    _instance_memo[sid] = started_at

    gap = int(body.get("gap") or 0)
    if gap > 0:
        rep["gap"] = gap
        _record_gap(state, after=after, gap=gap, body=body)
        log.warning("ledger consumer: pane %s lost %d submitted input event(s) to ledger "
                    "retention after seq %d — those turns are NOT recoverable from the "
                    "ledger (session_started_at=%s)", sid, gap, after, started_at)

    ctx = {"pane_id": sid, "runtime": pane["runtime"], "command": pane["command"],
           "cwd": pane["cwd"], "session_started_at": started_at}
    if state.pop("_salvaged_cursor", None):
        log.warning("ledger consumer: pane %s state file had an unparseable cursor — "
                    "replaying from seq 0 (idempotent); its records were salvaged", sid)
    # A PRE-SIDECAR state file may still hold its overflow inline. Migrate it now —
    # the dict is cleared only after the sidecar holds every entry (a failed migration
    # leaves the dict untouched: still durable, retried next tick).
    migrated = False
    if state.get("overflow"):
        try:
            _migrate_overflow_dict(sid, started_at, pane, state["overflow"])
            state["overflow"] = {}
            migrated = True
        except OSError as exc:
            rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
                f"overflow migration failed: {exc}"
            log.warning("ledger consumer: pane %s overflow sidecar migration failed "
                        "(%s) — the inline queue stays durable and retries next tick",
                        sid, exc)
    loaded_cursor = int(state.get("cursor") or 0)
    cursor = loaded_cursor

    # OVERFLOW DRAIN, before the new events: turns the full chat refused earlier get their
    # insertion attempt oldest-first, so a freed chat fills in seq order and drained turns
    # always precede their successors in the durable file. A FAILED drain halts the batch
    # right here — a newer turn written past the failed oldest one would overtake the
    # sequence in the durable file; the queue and the unread events retry next tick.
    drain_status = "clear"
    if _overflow_path(sid, started_at).exists():
        drain_status = _drain_sidecar(sid, started_at, pane, rep)
        rep["overflow_pending"] = drain_status != "clear"

    for event in (sorted(body.get("events") or [], key=lambda e: int(e.get("seq") or 0))
                  if drain_status != "failed" else ()):
        seq = int(event.get("seq") or 0)
        if seq <= after:
            continue                                   # the ledger promises > after; belt
        text = str(event.get("text") or "")
        if not text.strip():
            rep["dropped"] += 1                        # defensive: the ledger never emits one
            cursor = seq                               # cursor only — processed is recorded
            continue
        source = str(event.get("source") or "")
        if event.get("mixed"):
            rep["quarantined"] += 1
            _record_quarantine(state, event, "mixed", classifier=classifier)
            log.warning("ledger consumer: pane %s seq %d is mixed-provenance "
                        "(sources=%s) — quarantined, NOT recorded as a user turn: %r",
                        sid, seq, event.get("sources"), text[:80])
            cursor = seq
            continue
        if source not in ingress.SOURCES:
            rep["quarantined"] += 1
            _record_quarantine(state, event, "unknown_source", classifier=classifier)
            log.warning("ledger consumer: pane %s seq %d carries unknown provenance %r — "
                        "quarantined (the ledger records only %s)", sid, seq, source,
                        "/".join(ingress.SOURCES))
            cursor = seq
            continue
        verdict = CHAT if source == ingress.SENDBOX else classify(event, ctx)
        if verdict != CHAT:
            rep["quarantined"] += 1
            _record_quarantine(state, event,
                               "control" if verdict == CONTROL else "not_chat",
                               classifier=classifier)
            cursor = seq
            continue
        # Stamp the section at the ledger's COMMITTED submit moment, not at this consumer's
        # later write. Provider replies already use their source record's own timestamp; using
        # the sweep clock here can therefore make a fast reply look older than the prompt that
        # caused it. The overflow-drain path preserves this same value. A missing or malformed
        # legacy timestamp passes ``None`` and keeps append_user_message's write-time fallback.
        when = _submitted_when(event.get("at"))
        try:
            res = store.append_user_message(pane, text, now=when, source=source,
                                            input_seq=seq, session_started_at=started_at)
        except Exception as exc:  # noqa: BLE001 — retry the SAME seq next tick, in order
            rep["error"] = f"append raised at seq {seq}: {exc}"
            log.warning("ledger consumer: pane %s seq %d append failed (%s) — the batch "
                        "stops here so the turn is retried in order next tick", sid, seq, exc)
            break
        if res.get("ok") and (res.get("appended") or res.get("skipped") == "replayed_seq"):
            rep["appended" if res.get("appended") else "replayed"] += 1
            cursor = seq                               # advance ONLY once durable
            continue
        if res.get("ok") and res.get("skipped") == "size_cap":
            # A full chat cannot take the turn — but that is no longer where it dies. The
            # turn is appended to the durable OVERFLOW SIDECAR (full text, fsynced) and
            # the cursor advances past it honestly: the outcome IS durable, just not yet
            # in the transcript. Later events are not blocked behind it (no stall, no
            # silent loss when retention moves), and the drain above inserts the queue
            # the moment the chat can hold it. A sidecar that will not write means the
            # outcome is NOT durable — the batch stops and the cursor stays.
            try:
                _record_overflow(sid, started_at, pane, event)
            except OSError as exc:
                rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
                    f"overflow sidecar append failed at seq {seq}: {exc}"
                log.warning("ledger consumer: pane %s seq %d could not be queued to the "
                            "overflow sidecar (%s) — the batch stops here; the turn is "
                            "retried in order next tick", sid, seq, exc)
                break
            rep["overflowed"] += 1
            log.warning("ledger consumer: pane %s chat is at the append size cap — "
                        "seq %d queued to overflow (full text, durable) until the chat "
                        "can hold it: %r", sid, seq, text[:80])
            cursor = seq
            continue
        rep["error"] = f"append refused at seq {seq}: {res!r}"
        log.warning("ledger consumer: pane %s seq %d append refused (%s) — the batch "
                    "stops here so the turn is retried in order next tick", sid, seq, res)
        break
    state["cursor"] = cursor

    # ONE atomic persist for the whole batch, AFTER every outcome is durable, and only when
    # something changed (an idle pane costs its state-file read and nothing else). If the
    # persist fails, nothing in-memory survives to pretend otherwise: the next tick re-reads
    # from the old cursor and replays idempotently (the crash contract in the docstring).
    if cursor != loaded_cursor or gap > 0 or rep["drained"] or rep["overflow_retired"] \
            or migrated:
        path = _state_path(sid, started_at)
        if path.exists() and _read_state_file(path) is None:
            # Never overwrite an unreadable checkpoint blindly: it may hold everything
            # that matters in a form a human can still rescue. Preserve it beside the
            # fresh file instead of discarding it (the corruption half of the audit's
            # blocker 2 — the OTHER half the sidecar removed structurally).
            try:
                _atomic.replace(path, path.with_name(path.name + ".corrupt.bak"))
                log.warning("ledger consumer: pane %s state file was unreadable — "
                            "preserved as %s.corrupt.bak before rewriting", sid, path.name)
            except OSError:
                pass
        try:
            store._atomic_write_json(path, state)
        except OSError as exc:
            rep["error"] = (rep["error"] + "; " if rep["error"] else "") + \
                f"state persist failed: {exc}"
            log.warning("ledger consumer: pane %s cursor/quarantine persist "
                        "failed (%s) — the batch replays idempotently next tick", sid, exc)
    return rep


def consume_panes(panes, *, classify=None) -> dict:
    """One consumer tick over the live pane list — the archiver's hook (runtime/loops.py).

    Gated to the agent kinds the archive sweep serves (``CHAT_HISTORY_ARCHIVE_KINDS``): a
    plain shell's typed lines are shell commands, not conversation (§3 of the card names
    them as not-chat), and consuming them would mint chat files for non-agent panes. Dead
    panes are NOT skipped: an exited child's ledger is still readable while ptyd lists the
    session, and the operator's last message before an exit is exactly the one a live-only
    reader would lose.

    Fully guarded per pane: one bad pane costs its own tick and shows up in the aggregate,
    it never breaks the sweep. No-op when chat history is disabled. Returns ``{panes,
    appended, replayed, quarantined, dropped, overflowed, drained, gaps, errors,
    error_details}`` — the per-pane error TEXTS included, because an aggregate count makes
    "one racy tick" and "recorded nothing for six hours" indistinguishable.
    """
    if not store._enabled():
        return {"panes": 0, "appended": 0, "replayed": 0, "quarantined": 0,
                "dropped": 0, "overflowed": 0, "drained": 0, "gaps": 0, "errors": 0,
                "error_details": {}}
    kinds = {str(k).strip().lower() for k in getattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ())}
    out = {"panes": 0, "appended": 0, "replayed": 0, "quarantined": 0,
           "dropped": 0, "overflowed": 0, "drained": 0, "gaps": 0, "errors": 0,
           "error_details": {}}
    for row in panes or []:
        sid = str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()
        if not sid or str((row or {}).get("agent_kind") or "").strip().lower() not in kinds:
            continue
        if _idle_since_last_tick(sid, row):
            out["skipped_idle"] = out.get("skipped_idle", 0) + 1
            continue
        try:
            rep = consume_pane(row, classify=classify)
        except Exception as exc:  # noqa: BLE001 — one pane must never break the sweep
            log.warning("ledger consumer: pane %s tick failed (%s)", sid, exc)
            out["errors"] += 1
            out["error_details"][sid] = f"tick failed: {exc}"
            continue
        out["panes"] += 1
        for key in ("appended", "replayed", "quarantined", "dropped",
                    "overflowed", "drained"):
            out[key] += rep[key]
        # ONLY A CLEAN, COMPLETE TICK EARNS A SKIP. The first version of this remembered the
        # clock whenever a queue looked drained, and two suite tests caught it immediately: a
        # failed append retries on the NEXT tick without any new input, and a rotation drains a
        # sidecar the same way. Both are work that arrives with `last_activity` unchanged, so any
        # unfinished state must forget the memo rather than encode a second special case.
        activity = (row or {}).get("last_activity")
        # `overflow_pending` is the QUEUE ITSELF, reported by the drain that just looked at it —
        # not inferred from this tick's counters. A tick can report zero overflowed and zero
        # drained while three turns still sit in the sidecar waiting for a rotation, which is
        # exactly the case a suite test caught.
        unfinished = (bool(rep.get("error")) or bool(rep.get("gap"))
                      or bool(rep.get("overflowed")) or bool(rep.get("overflow_pending")))
        if activity in (None, "") or unfinished:
            _activity_memo.pop(sid, None)
        else:
            _activity_memo[sid] = str(activity)
        out["gaps"] += 1 if rep["gap"] else 0
        if rep["error"]:
            out["errors"] += 1
            out["error_details"][sid] = rep["error"]
    try:
        _housekeeping()
    except Exception:  # noqa: BLE001 — housekeeping is never a tick failure
        pass
    return out


# --- operator surface (read-only; never ticks, never writes) --------------------

def _report_one_pane(row: dict) -> dict:
    """Read durable consumer state + overflow for ONE live pane. Never mutates anything."""
    sid = str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()
    kind = str((row or {}).get("agent_kind") or "").strip().lower()
    conditions: list = []

    # Resolve the session instance before any path is built. Prefer the memo (what the
    # consumer last used), then the pane row, then a ledger probe — never invent one.
    started_at = _instance_memo.get(sid)
    if started_at in (None, ""):
        started_at = (row or {}).get("created_at")
    if started_at in (None, ""):
        started_at = None
    probe = ptyd_client.input_log(sid, after=0) if sid else None
    if probe is not None and probe.get("session_started_at") not in (None, ""):
        body_started = probe.get("session_started_at")
        if started_at is None:
            started_at = body_started
        elif str(body_started) != str(started_at):
            conditions.append("session_started_at_mismatch")
            # Trust the ledger's stamp for path keys — it is the session instance.
            started_at = body_started

    cursor = None
    gap_count = 0
    gap_lost = 0
    quarantine_depth = 0
    if started_at is None:
        conditions.append("missing_session_started_at")
    else:
        state_path = _state_path(sid, started_at)
        if not state_path.exists():
            conditions.append("missing_state")
            cursor = 0
        else:
            raw = _read_state_file(state_path)
            if raw is None:
                conditions.append("state_unreadable")
            else:
                if str(raw.get("session_started_at")) != str(started_at):
                    conditions.append("state_instance_mismatch")
                    cursor = 0
                else:
                    cursor = int(raw.get("cursor") or 0)
                    if raw.get("_salvaged_cursor"):
                        conditions.append("cursor_salvaged")
                    gaps = raw.get("gaps") or {}
                    if isinstance(gaps, dict):
                        gap_count = len(gaps)
                        gap_lost = sum(int(g.get("lost") or 0)
                                       for g in gaps.values() if isinstance(g, dict))
                    quarantine = raw.get("quarantine") or {}
                    if isinstance(quarantine, dict):
                        quarantine_depth = len(quarantine)
        if state_path.with_name(state_path.name + ".corrupt.bak").exists():
            conditions.append("corrupt_bak")

    overflow_depth = 0
    if started_at is not None:
        opath = _overflow_path(sid, started_at)
        if opath.exists():
            loaded = _overflow_load(opath)
            if loaded is None:
                conditions.append("overflow_unreadable")
            else:
                overflow_depth = len(_overflow_live(loaded))

    ledger_head_seq = None
    if sid:
        # Prefer a cursor-scoped read when we have one; fall back to the probe above.
        body = probe
        if cursor is not None and cursor > 0:
            body = ptyd_client.input_log(sid, after=int(cursor))
        if body is None:
            conditions.append("ledger_unreachable")
        else:
            try:
                ledger_head_seq = int(body.get("seq") or 0)
            except (TypeError, ValueError):
                conditions.append("ledger_unreadable")
                ledger_head_seq = None

    cursor_behind = (cursor is not None and ledger_head_seq is not None
                     and cursor < ledger_head_seq)
    error_streak = int(_error_streaks.get(sid, 0) or 0)
    last_error = _error_last.get(sid) if error_streak else None
    if last_error is None and error_streak:
        last_error = ""
    flagged = bool(overflow_depth > 0 or cursor_behind or error_streak > 0)

    return {
        "pane_id": sid,
        "agent_kind": kind,
        "session_started_at": (str(started_at) if started_at is not None else None),
        "cursor": cursor,
        "ledger_head_seq": ledger_head_seq,
        "cursor_behind": cursor_behind,
        "gap_count": gap_count,
        "gap_lost": gap_lost,
        "quarantine_depth": quarantine_depth,
        "overflow_depth": overflow_depth,
        "last_error": last_error,
        "error_streak": error_streak,
        "conditions": conditions,
        "flagged": flagged,
    }


def report_consumer_state(panes=None) -> dict:
    """READ-ONLY operator surface for the direct-terminal ledger consumer.

    Reports durable cursor/gap/quarantine state, overflow sidecar depth, ledger head,
    and in-process error streaks for every live agent pane the consumer would serve.
    Never advances a cursor, never drains a queue, never writes a state file, and never
    drives a consumer tick.

    Degrades honestly:
      * ptyd unreachable (``list_sessions_checked`` is ``None``) → top-level
        ``condition: "ptyd_unreachable"`` and no silent empty rows that look healthy;
      * a missing / unparseable state file, a ``.corrupt.bak`` beside it, an unreadable
        overflow sidecar, or a failed ledger read → per-pane ``conditions`` entries.
    """
    generated = datetime.now().astimezone().isoformat(timespec="seconds")
    empty_totals = {
        "panes": 0, "flagged": 0, "behind": 0, "overflow_depth": 0,
        "quarantine_depth": 0, "gap_count": 0, "gap_lost": 0, "error_streaks": 0,
    }
    if not store._enabled():
        return {"ok": True, "condition": "chat_history_disabled",
                "generated_at": generated, "panes": [], "totals": empty_totals}

    # Positive proof of liveness — same contract as the prune. Folding failure into
    # "zero panes" would look identical to a healthy empty host.
    sessions = ptyd_client.list_sessions_checked()
    if sessions is None:
        return {"ok": False, "condition": "ptyd_unreachable",
                "generated_at": generated, "panes": [], "totals": empty_totals}

    if panes is None:
        try:
            from observatory import holo_terminal
            panes = holo_terminal.list_panes_rich()
        except Exception as exc:  # noqa: BLE001
            log.warning("ledger consumer report: list_panes_rich failed (%s)", exc)
            return {"ok": False, "condition": "pane_list_failed",
                    "generated_at": generated, "panes": [], "totals": empty_totals,
                    "error": str(exc)}

    kinds = {str(k).strip().lower() for k in getattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ())}
    rows = []
    for row in panes or []:
        sid = str((row or {}).get("pane_id") or (row or {}).get("addr") or "").strip()
        if not sid:
            continue
        kind = str((row or {}).get("agent_kind") or "").strip().lower()
        if kind not in kinds:
            continue
        try:
            rows.append(_report_one_pane(row))
        except Exception as exc:  # noqa: BLE001 — one pane never poisons the surface
            log.warning("ledger consumer report: pane %s failed (%s)", sid, exc)
            rows.append({
                "pane_id": sid, "agent_kind": kind, "session_started_at": None,
                "cursor": None, "ledger_head_seq": None, "cursor_behind": False,
                "gap_count": 0, "gap_lost": 0, "quarantine_depth": 0,
                "overflow_depth": 0, "last_error": str(exc), "error_streak": 0,
                "conditions": ["report_failed"], "flagged": True,
            })

    totals = {
        "panes": len(rows),
        "flagged": sum(1 for r in rows if r.get("flagged")),
        "behind": sum(1 for r in rows if r.get("cursor_behind")),
        "overflow_depth": sum(int(r.get("overflow_depth") or 0) for r in rows),
        "quarantine_depth": sum(int(r.get("quarantine_depth") or 0) for r in rows),
        "gap_count": sum(int(r.get("gap_count") or 0) for r in rows),
        "gap_lost": sum(int(r.get("gap_lost") or 0) for r in rows),
        "error_streaks": sum(1 for r in rows if int(r.get("error_streak") or 0) > 0),
    }
    return {"ok": True, "condition": None, "generated_at": generated,
            "panes": rows, "totals": totals}
