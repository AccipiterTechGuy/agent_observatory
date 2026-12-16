"""runtime.loops — the service's background loops and the passes they drive.

Moved verbatim out of ``app.py`` (which re-exports every name below, so its
existing call sites — ``app._poller_loop``, ``app._poll_once``, ``app.gather_panes``,
``app._archive_chat_history_once``, ``app._crew_autoresume``, … — keep working
unchanged) as part of the app.py → api/ + runtime/ split (A4). One purpose-named
category: **the work this process does on a timer, with no HTTP request behind it.**

Three loops live here:

* **poller** — ``_poller_loop`` → ``_poll_once`` → the three passes
  (``_pane_state_pass``, ``_build_snapshot_safe``, ``_history_pass``) + WS delta
  broadcast. Also ``gather_panes``, the live pane view the loop engine's own
  supervisor loop is handed.
* **archiver** — ``_chat_history_archiver_loop`` → ``_archive_chat_history_once``
  → ``_sync_code_and_tools``, plus the ``_archive_watch`` change-tag dict that
  makes an idle pane free (it is the fix for the 555 MB chat-file feedback loop —
  see the comment on it below).
* **crew boot auto-resume** — ``_crew_autoresume``: runs ONCE at boot and
  reconstructs still-running crews. It deliberately NEVER auto-drives them.

What did NOT move, on purpose:

* ``_lifespan`` STAYS in app.py — it is the ASGI app's own wiring, and the five
  ``_tasks.append`` calls in it are ORDERED (poller populates ``_board`` before
  anything reads it) and must not be reordered. The per-tick flag read inside the
  autofeed loop IS the no-restart Settings toggle.
* ``_screen_parser_for`` stays in app.py: its other callers are the session-log
  and recordings routes, which move to ``api/`` in a later card. ``_history_pass``
  reaches it through a call-time import (see there) rather than dragging a parser
  dispatcher into the loops category.

This module is INSIDE the startup self-check's scanned set (``runtime/`` is
scanned by ``runtime.guard._runtime_sources``), exactly as app.py was. That is
already true of everything here: the archiver's only filesystem writes happen
inside ``chat_history`` / ``tool_calls`` / ``code_history`` / ``recorder``, which
are SIBLING packages owning their own writes — this module contributes zero
write-AST of its own, and must keep it that way.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from common import phase_timing
from runtime import executors
from observatory import config
from observatory import holo_terminal
from observatory import snapshot as snapshot_mod
from observatory import hermes_transcript as hermes_transcript_mod
from observatory import hermes_pane_tag as hermes_pane_tag_mod
from observatory import grok_transcript as grok_transcript_mod
from observatory import kimi_transcript as kimi_transcript_mod
from observatory import qwen_transcript as qwen_transcript_mod
from observatory import antigravity_transcript as antigravity_transcript_mod
from observatory import claude_transcript as claude_transcript_mod
from observatory import codex_transcript as codex_transcript_mod
from observatory import opencode_screen as opencode_screen_mod
from observatory import wavefront_transcript as wavefront_transcript_mod
from observatory import history_extractors as history_extractors_mod
# The pane recorder is a SIBLING package (like crew/): it owns ALL of its filesystem
# writes, so importing it + calling its functions adds ZERO write-AST to this read-only
# module. The startup self-check only scans app.py + observatory/**, api/**, runtime/** (S1/S12), never recorder/.
from recorder import store as _recorder
from loop_engine.models import PaneSnapshot

from runtime.state import _board, _iso_now, _now, _pane_state, _session_store

# app.py configures the handlers on this logger at import time; grabbing it by name
# here yields the SAME logger object, so every line below still reads
# "agent_observatory: ..." exactly as it did from app.py.
import logging

log = logging.getLogger("agent_observatory")


# ---------------------------------------------------------------------------
# Archiver — background chat-history sweep
# ---------------------------------------------------------------------------
# Change-watcher for the archive sweep: pane addr -> a small "data tag" of what was last archived
# (durable transcript: path+mtime+size; terminal-derived: a hash of the capture). The sweep runs
# every few seconds over EVERY live agent pane, but a transcript only changes when the agent
# actually produces a turn. If the tag is unchanged we skip the pane entirely — no read_tail, no
# parse, no sync — so an idle/unwatched agent costs one stat() instead of re-reading a (possibly
# huge) transcript on every tick. This is the fix for the per-tick re-read that fed a 555 MB chat.
_archive_watch: dict = {}

# ---------------------------------------------------------------------------
# TWO INGRESS DOORS FOR A HUMAN TURN (chat_history/ingress.py)
# ---------------------------------------------------------------------------
# A user turn is not CLI-specific — it is what a person typed — and it enters the archive
# through exactly one of two doors, each recorded ONCE:
#
#   observatory_sendbox  the obs composer / ``POST /api/pane/{addr}/send`` →
#                        ``chat_history.append_user_message(source=ingress.SENDBOX)``, written
#                        synchronously at send time with the exact text and the real stamp.
#   direct_terminal      typed straight into the pane (or engine-written to the PTY). The
#                        ONLY evidence is the pane's own screen, so THIS sweep is its ingress:
#                        every parser emits its user rows (``emit_user=True``), and
#                        ``chat_history.store.sync_messages`` reconciles them against the
#                        chat's stored turn sequence BY POSITION before recording what is new.
#
# 2026-07-24 (ddb5749) instead dropped every parser user block ("single-source"), which did end
# the echo/dedup bug class (antigravity's input-box echo growing 5×, kimi's user-turn churn)
# — by deleting the data. Live evidence chat_20260802_153730_08eca863.md is that trade coming
# due: a codex talk archived with both of its prompts missing AND its one streamed reply stored
# as ten growing prefix sections, because the assistant position anchor is counted from stored
# user turns and collapses to -1 without them. The echo class is now handled where it belongs —
# ``ingress.is_human_turn`` rejects CLI furniture, and position (never text) decides sameness,
# so a repaint aligns onto the turn it re-renders while a genuine repeat stays its own turn.


def _capture_signature(kind: str, cap: str, extra: str | None = None) -> str:
    """The archive watcher's content signature for one pane's capture.

    EVERY KIND BUT HERMES hashes the capture verbatim — byte-for-byte what this line has always
    computed (``sha1(cap + extra)``), so no other CLI's gating changes at all.

    HERMES ONLY (per-kind branch, run 2026-07-26_0005 F1): hermes' footer paints a ticking clock
    every second and its strip feed turns each repaint into NEW ROWS, so both the ptyd
    ``last_activity`` tuple and a raw capture hash change forever — an IDLE hermes pane was
    re-parsed and re-synced on EVERY sweep, for stores that never changed (a cost bug, never a
    corruption one: the files stayed byte-identical). Its signature is therefore taken from the
    capture with the repaint frame MASKED OUT (``hermes_transcript.sweep_signature_lines``), which
    is stable while the pane is idle and changes the moment a real content row is painted.
    The masking is signature-only — when the sweep does run it parses the FULL capture."""
    text = cap + (extra or "")
    if (kind or "").lower() == "hermes":
        text = "\n".join(hermes_transcript_mod.sweep_signature_lines(text.splitlines()))
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()


def _extract_frames(addr, kind, cap) -> list:
    """The line-frames this kind's code/tool sync reads — one list per frame, in order.

    Every kind reads the live SCREEN. A kind in ``config.SCROLLBACK_EXTRACT_KINDS`` reads the
    scrollback strip AS WELL, and the two are read TOGETHER rather than one instead of the
    other, because each is blind where the other sees. Measured 2026-08-11 on live claude panes
    (run 2026-08-10_0002), on the same ring:

      * the STRIP has the depth: rows that have SCROLLED OFF carry real newlines into the ring,
        so the strip holds them as separate lines long after the screen has lost them (a
        four-step journey ring: strip 618 lines, 10 tool calls, 5 code changes);
      * the STRIP is blind to the PRESENT: the rows still on screen are a repaint blob with no
        newlines in it at all, so a strip taken mid-turn puts the whole live session on ONE
        line and the line-based extractors read 0 from it (measured, verbatim: a capture whose
        line 38 held the entire session, ``●Write(probe_zz.py)`` glued into it);
      * the SCREEN is the settled present, correctly spaced, and only ~43 rows deep.

    Reading only the strip is what left a claude leg at code=0 with the file demonstrably
    written. The stores dedup by content digest, so a call seen in both frames is stored once.

    (A taller pyte render is NOT a third option and was measured, not assumed: claude repaints
    in place, so ``pyte.HistoryScreen`` ends a whole journey with an EMPTY history — a 400-row
    grid returns exactly the 43-row screen. Depth for these kinds exists only in the strip.)
    """
    frames = []
    if (kind or "").lower() in getattr(config, "SCROLLBACK_EXTRACT_KINDS", set()):
        strip = holo_terminal.capture(addr, scrollback=config.LIVE_PANE_SCROLLBACK)
        if strip:
            frames.append(strip.splitlines())
    frames.append((cap or "").splitlines())
    return frames


def _sync_code_and_tools(addr, kind, cap, pane) -> None:
    """Phase D: extract tool calls + code changes from the screen capture and sync to stores.

    Best-effort, fully guarded — never breaks the chat sweep. Gated by
    ``config.TOOL_CALLS_ENABLED`` / ``config.CODE_HISTORY_ENABLED``. The stores themselves dedup
    full-history (idempotent on repeated sweeps). The extractors are PURE: they read only the
    passed-in screen capture, never any CLI's private storage, and do no I/O. ONE narrow,
    declared exception (operator adjudication 2026-07-30, option (a)): an extractor module may
    arm ``WANTS_PANE_KEY = True`` — the same opt-in idiom as
    ``grok_store.STALE_REPRESENTATION_GATE`` — and only then receives ``pane_key=``, the pane's
    id (ptyd ids are ``secrets.token_hex(6)``, never reused — closed_session_history.py:28,
    pty_terminal/ptyd/manager.py:81) read off the ``pane`` dict ALREADY in hand here (no new
    registry, no I/O). grok's code extractor arms it so its render-churn settle can key its
    held-best per pane; the other extractors are still called with the screen lines ALONE,
    signatures and purity untouched.
    """
    if not (getattr(config, "TOOL_CALLS_ENABLED", True) or getattr(config, "CODE_HISTORY_ENABLED", True)):
        return
    pair = history_extractors_mod.extractors_for(kind)
    if pair is None:
        return
    tool_fn, code_fn = pair
    try:
        # The scroll-off class (SCROLLBACK_EXTRACT_KINDS: qwen, claude) reads the strip AND the
        # screen; every other kind reads the screen alone. `_extract_frames` carries the
        # measurement for why it is both, not either.
        frames = _extract_frames(addr, kind, cap)
        if getattr(config, "TOOL_CALLS_ENABLED", True):
            from tool_calls import store as tool_calls_store
            calls = [c for lines in frames for c in tool_fn(lines)]
            tool_calls_store.sync_tool_calls(pane, calls, source=kind)
        if getattr(config, "CODE_HISTORY_ENABLED", True):
            from code_history import store as code_history_store
            code_mod = sys.modules.get(getattr(code_fn, "__module__", "") or "")
            if getattr(code_mod, "WANTS_PANE_KEY", False):
                # The declared opt-in (see the docstring): only a module that arms the flag
                # gets the pane identity — an in-memory string, derived from the pane dict
                # already here. Identity was dropped at this call site before 2026-07-30.
                # The key is the pane ID ALONE: ptyd ids are secrets.token_hex(6), never
                # reused (closed_session_history.py:28, pty_terminal/ptyd/manager.py:81), so
                # the id is already unique per pane lifetime. Deliberately NO re-read field
                # (created_at et al.) in the key — a field that comes back absent or altered
                # mid-session would silently change the key and strand the extractor's
                # held-best slot, with no test failing: the same silent-degradation class
                # the render-churn card exists to fix.
                # A pane-keyed extractor is STATEFUL (grok's render-churn settle holds a
                # per-pane best), so it is called ONCE, on the live screen — the frame it was
                # built for. grok is not a scrollback kind, so that is the only frame anyway;
                # spelling it out keeps a future scrollback kind from silently churning a
                # held-best slot twice per sweep.
                pane_key = str((pane or {}).get("pane_id") or (pane or {}).get("addr") or addr)
                changes = code_fn(frames[-1], pane_key=pane_key)
            else:
                changes = [c for lines in frames for c in code_fn(lines)]
            code_history_store.sync_code_changes(pane, changes)
    except Exception as exc:
        log.warning("code/tool sync skipped for %s (%s)", addr, exc)


# ARCHIVE AGE (capacity card 2): how stale the chat archive can get. ``archive_age`` is the time
# from the end of the previous OBSERVED sweep to the end of this one — the longest a change made
# right after one sweep waits for the next to archive it (cadence + executor queueing + the sweep
# itself). Only a sweep that got a trusted pane list from ptyd counts as observed: a sweep that
# could not enumerate (ptyd down, a malformed answer) archives nothing, so it neither logs an age
# nor restarts the clock (audit rework #2). Instead each such sweep logs ``archive_unobserved``:
# the time since the last observed sweep, so an outage shows as a growing age, never as a healthy
# cadence. ``pane_lag_s`` rides along on ``archive_age``: among the panes this sweep re-archived,
# the longest gap between the pane's latest output (ptyd's last_activity) and the end of the
# sweep. Both go through ``phase_timing.note`` (minute summary; a line past ARCHIVE_AGE_SLOW_S).
_archive_age: Dict[str, Any] = {"last_done": None}
ARCHIVE_AGE_SLOW_S = 30.0
_SWEEP_LOCAL_FIELDS = ("archived_activity", "observed")


def _archive_chat_history_once() -> None:
    """One chat-history archive sweep, timed per phase (capacity card 2026-11-20_0001 — see
    ``common/phase_timing``). The sweep itself is :func:`_archive_chat_history_sweep`."""
    clock = phase_timing.PassClock("archive_sweep")
    fields: Dict[str, Any] = {}
    try:
        _archive_chat_history_sweep(clock, fields)
    finally:
        clock.finish(**{k: v for k, v in fields.items() if k not in _SWEEP_LOCAL_FIELDS})
        _note_archive_age(fields, time.monotonic())


def _note_archive_age(fields: Dict[str, Any], done: float) -> None:
    previous = _archive_age["last_done"]
    if not fields.get("observed"):
        if previous is not None:
            phase_timing.note("archive_unobserved", done - previous, slow_s=ARCHIVE_AGE_SLOW_S)
        return
    _archive_age["last_done"] = done
    if previous is None:
        return
    wall = time.time()
    lags = [max(0.0, wall - float(a)) for a in fields.get("archived_activity") or ()
            if isinstance(a, (int, float)) and not isinstance(a, bool)]
    extra = {"pane_lag_s": round(max(lags), 3), "panes": len(lags)} if lags else {}
    phase_timing.note("archive_age", done - previous, slow_s=ARCHIVE_AGE_SLOW_S, **extra)


def _archive_chat_history_sweep(clock, fields) -> None:
    """Sweep every live stable-history agent pane into chat_history.

    The on-view assistant capture in ``/api/session_log`` only runs when a pane is opened, so a
    turn that finishes while the pane is never looked at could be missed. This sweep captures
    each live pane's rendered terminal ONCE and feeds it through the per-kind dedicated parser
    (``claude_transcript`` / ``codex_transcript`` / ``opencode_screen`` / qwen / antigravity /
    grok / hermes / wavefront) into the shared ``❯ user`` / ``● assistant`` marker stream
    that ``chat_history.sync_messages`` consumes. USER-TURN SOURCE: this sweep is the
    ``direct_terminal`` ingress door (see the block at the top of this module) — every pane is
    parsed with BOTH roles, and the store reconciles the user blocks by ordinal position, so a
    turn the obs send route already recorded is never written twice and a turn typed straight
    into the terminal is written exactly once. **No kind reads
    durable agent storage anymore** (Phase C: claude/codex/opencode no longer touch
    ``~/.claude`` JSONL, ``~/.codex`` rollout JSONL, or opencode SQLite) — the sweep is now
    fully SCREEN-driven and survives an empty agent home dir. Hash-deduped against the on-view
    path → idempotent.
    A per-pane change-watcher (``_archive_watch``) skips any pane whose captured screen is
    byte-identical to the last sweep, so an idle agent costs nothing. Fully guarded — one bad
    pane never breaks the sweep. The ONLY filesystem write is inside chat_history (a sibling
    of the read-only observatory/ package), never here."""
    # The MASTER switch is checked before ANY work — with chat history disabled the whole
    # function is a no-op, and that includes polling ptyd for the pane list: a disabled
    # recorder must not keep interrogating the thing it records.
    if not getattr(config, "CHAT_HISTORY_ENABLED", True):
        return
    consumer_on = getattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", True)
    archive_on = getattr(config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    if not (consumer_on or archive_on):
        return
    try:
        from chat_history import store as chat_history
        panes = holo_terminal.list_panes_rich()
    except Exception:
        return
    listed_at = time.monotonic()
    clock.mark("list")
    fields["panes"] = len(panes)
    # A transport/schema failure is not a positively observed empty daemon.  ptyd's ordinary
    # list API remains list-compatible for the UI, but carries this provenance so lifecycle GC
    # can fail safe instead of retiring every row during an outage.
    if not getattr(panes, "enumeration_ok", True):
        log.warning("chat-history pane enumeration failed — provider GC/tick skipped")
        return
    fields["observed"] = True       # a trusted list: this sweep counts for ``archive_age``
    # THE LEDGER CONSUMER, FIRST (chat_history/ledger_consumer.py): ptyd's committed input
    # ledger is the identity-grade source for human turns, and it must reach the store
    # BEFORE the screen sweep below parses the same pane — the sweep's ordinal
    # reconciliation then aligns the on-screen echo onto the turn the consumer already
    # wrote instead of minting a seq-less direct_terminal section for it. It is gated on
    # its OWN switch, NOT on the screen archiver's: when the legacy screen lane retires,
    # input-ledger consumption must keep running whenever chat history is enabled. Fully
    # guarded: the consumer holds no state the sweep depends on, and a consumer failure
    # must never cost the sweep (nor the reverse). Zero write-AST here, exactly like the
    # sweep's own calls — the consumer's writes all live inside chat_history/.
    ledger_swept = False
    if consumer_on:
        try:
            from chat_history import ledger_consumer
            consumed = ledger_consumer.consume_panes(panes)
            ledger_swept = True
            # THROTTLED (item 8). Unconditional, this fired every sweep while gaps or errors held —
            # ~10,800 lines/day. The decision lives beside the per-pane throttle it now matches.
            notice = ledger_consumer.aggregate_notice(consumed)
            if notice is not None:
                level, payload = notice
                getattr(log, level)("ledger consumer tick: %s", payload)
        except Exception as exc:  # noqa: BLE001
            log.warning("ledger consumer pass failed (%s)", exc)
    clock.mark("ledger_consumer")
    # CLOSE-BYPASS GC.  The consumer has had its legitimate final opportunity first; missing
    # rows are then candidates/retired, and only the live remainder reaches the normal provider
    # tick below.  Two sweeps + minimum age are enforced durably by the lifecycle package.
    try:
        from chat_history import pane_lifecycle
        gc_report = pane_lifecycle.reconcile_live_panes(panes)
        for pane_id, warning in (gc_report.get("warnings") or {}).items():
            log.warning("provider GC finalization warning for %s: %s", pane_id, warning)
    except Exception as exc:  # noqa: BLE001 — GC failure freezes rows; it never re-arms screen
        log.warning("provider lifecycle reconciliation failed (%s)", exc)
    clock.mark("provider_gc")
    # THE PROVIDER COORDINATOR (chat_history/provider_coordinator.py): panes spawned with a
    # minted claude --session-id read their Conversation from the vendor JSONL instead of the
    # screen. Runs on the archiver's cadence, AFTER the ledger consumer (user turns first, same
    # ordering rule as the sweep) and INDEPENDENT of the screen archiver's switch — it is its
    # own lane, not a screen parser. Fully guarded, writes all inside chat_history/. The id set
    # it returns is the sweep's demotion gate below: for those panes the screen parse becomes a
    # CONTROL (divergence check) and writes nothing to the Conversation store.
    provider_pc = None
    provider_ids: set = set()
    try:
        from chat_history import provider_coordinator as provider_pc
        provider_ids = set(provider_pc.provider_pane_ids())
    except Exception as exc:  # noqa: BLE001
        log.warning("provider registry read failed (%s)", exc)
        provider_pc, provider_ids = None, set()
    if provider_pc is not None and provider_ids:
        try:
            provider_pc.tick(panes, ledger_swept=ledger_swept)
        except Exception as exc:  # noqa: BLE001
            # The DEMOTION GATE (provider_ids) survives a tick failure on purpose: a coordinator
            # defect must freeze a provider pane's lane visibly, never quietly re-arm the screen
            # writer for it — no mid-session source switching, in either direction.
            log.warning("provider coordinator pass failed (%s)", exc)
    clock.mark("provider_tick")
    if not archive_on:
        return
    # SHARED CAPTURES (capacity card 2): within this sweep, a pane's screen/strip read by another
    # background pass after this sweep listed the panes (or under the same activity key) is reused
    # instead of read again — see ``holo_terminal.capture_tick``.
    # Its strip reads are ORDERED (numbered in ptyd's serve order) so the history pass can reuse
    # them for the recorder within a tick; screen reads and page routes are never ordered.
    with holo_terminal.capture_tick(panes, listed_at), holo_terminal.ordered_strip_reads():
        fields["archived_activity"] = _archive_screen_sweep(
            panes, provider_ids, provider_pc, chat_history)
    clock.mark("screen_sweep")


def _archive_screen_sweep(panes, provider_ids: set, provider_pc, chat_history) -> list:
    """The archive sweep's per-pane screen pass (inside its ``capture_tick``). Returns the
    ``last_activity`` of every pane whose changed screen it parsed (for ``archive_age``)."""
    archived: list = []
    kinds = getattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude", "codex"))
    for p in panes:
        kind = (p.get("agent_kind") or "").lower()
        addr = p.get("pane_id")
        if kind not in kinds or not addr:
            continue
        try:
            # Phase C: ALL archive kinds (claude/codex/opencode + the terminal-only runtimes
            # qwen/antigravity/grok/hermes/wavefront) are now SCREEN-scrape — read the rendered
            # terminal via the per-runtime dedicated parser and feed the shared `❯ user` /
            # `● assistant` marker stream into chat_history. No kind reads durable storage
            # anymore; that is the founding "full independence" requirement. The legacy
            # JSONL/SQLite readers are still imported (Phase E deletes them + the
            # no-agent-folder-read assertion) but no longer called by the sweep.
            # Alt-screen runtimes can scroll the submitted user marker and early reply rows out of
            # the visible viewport before a long turn completes. Their dedicated parsers need the
            # ANSI-stripped PTY ring so the whole turn remains structurally parseable. Grok is still
            # inline in this run; its pending alt-screen migration needs separate live parity proof.
            # Antigravity gets the FULL ring, not the 400-row window: it paints replies char-by-char,
            # flooding the ring with growth frames, so one settled repaint of a long turn spans far
            # more raw rows than kimi's atomic frames (live 2026-07-23: a 90-row story = 6.3k raw
            # rows). Its parser dedups the frames; the store dedups the sweeps.
            # ANTIGRAVITY also gets the LIVE SCREEN as a second, independently scanned stream
            # (extra_lines): the ring's strip keeps only the streaming-era char-paint freezes of
            # the LATEST turn — its settled form lives solely on the visible screen until later
            # output scrolls it into history (live 2026-07-23: "say hi" stored as the cut
            # "Hi! How can" while the screen showed the full row). Never concatenate the two —
            # a seam leaks the previous turn's rows into the open turn's windows and scrambles
            # turn order (verified live). The screen goes into the watcher hash too: the moment
            # generation finishes, only the screen may change while the ring stands still.
            # ACTIVITY PRE-GATE: ptyd's own last_activity clock (plus pane size) tells us the
            # pane emitted NOTHING since the last processed sweep — the captures would render
            # byte-identical content, so skip them ENTIRELY. This is the idle-load fix: the
            # content-hash watcher below already skipped the REPARSE for an unchanged capture,
            # but the captures themselves ran every ~8s regardless — and antigravity's
            # full-ring strip is the heaviest capture of any CLI (~1.4 MB of raw PTY bytes
            # through the emulator, plus the screen as a second stream). Idle panes now cost
            # one list_sessions row (already fetched above) and nothing else. A resize is part
            # of the key: pyte re-wraps without any new bytes. A MISSING last_activity (older
            # ptyd, unit tests) proves nothing → fall through and capture as before.
            # PER-KIND (hermes, F1): its footer clock ticks every second, so last_activity IS
            # wall clock and this tuple can never repeat — the tuple gate could never skip an
            # idle hermes pane, which then paid a parse + three store syncs every ~8s forever.
            # Hermes alone falls through to the CONTENT signature below (the repaint frame
            # masked out); every other kind keeps this tuple gate byte-identical.
            act = (p.get("last_activity"), p.get("pane_width"), p.get("pane_height"))
            prev = _archive_watch.get(addr)
            if kind != "hermes" and act[0] is not None and prev is not None and prev[0] == act:
                continue
            # ONE call for all four kinds. This used to read `scrollback=1` for antigravity and
            # `scrollback=config.LIVE_PANE_SCROLLBACK` for the other three, which selects between
            # two IDENTICAL calls: `capture` reads `scrollback` only as `is not None`. Six
            # commits corrected the sentences describing this line while the line itself still
            # said 1-vs-400, and a reader modelled the seam from it — an offline stub gave
            # antigravity a one-row window because this said 1, and invented a whole CLI's row in
            # a measurement. (`extra` below IS a real distinction and stays.)
            cap = (holo_terminal.capture(addr, scrollback=config.LIVE_PANE_SCROLLBACK)
                   if kind in ("antigravity", "qwen", "hermes", "kimi")
                   else holo_terminal.capture(addr))
            extra = holo_terminal.capture(addr) if kind == "antigravity" else None
            # Watcher, second layer: bytes can arrive without changing the RENDERED content
            # (terminal query responses, cursor moves) — skip the reparse when the capture is
            # byte-identical to the last processed one. Stored with the activity key so the
            # pre-gate above can skip the captures themselves next sweep. For hermes this IS
            # the gate (see _capture_signature): the same signature means no content row was
            # painted, so the parse and the three store syncs are skipped.
            content_hash = _capture_signature(kind, cap, extra)
            if prev is not None and prev[1] == content_hash:
                _archive_watch[addr] = (act, content_hash)
                continue
            cap_lines = cap.splitlines()
            parser = (qwen_transcript_mod if kind == "qwen"
                      else antigravity_transcript_mod if kind == "antigravity"
                      else grok_transcript_mod if kind == "grok"
                      else kimi_transcript_mod if kind == "kimi"
                      else wavefront_transcript_mod if kind == "wavefront"
                      else claude_transcript_mod if kind == "claude"
                      else codex_transcript_mod if kind == "codex"
                      else opencode_screen_mod if kind == "opencode"
                      else hermes_transcript_mod if kind == "hermes"
                      else None)   # every archive kind is covered above; None is a defensive no-op
            if parser is None:
                continue
            pane = chat_history.resolve_pane(addr)
            # BOTH ROLES (see the block at the top of this module): this sweep is the
            # ``direct_terminal`` ingress door, so every parser emits its user rows. The two
            # parsers carrying the kwarg are passed emit_user=True explicitly — that is their
            # default, but naming it here keeps the sweep's ingress role readable at the call
            # site instead of resting on a default that was flipped once already.
            lines = (parser.parse(cap_lines, include_tools=False,
                                  extra_lines=(extra or "").splitlines(), emit_user=True)
                     if kind == "antigravity"
                     else parser.parse(cap_lines, include_tools=False, emit_user=True)
                     if kind == "kimi"
                     else parser.parse(cap_lines, include_tools=False))
            if lines:
                if addr in provider_ids and provider_pc is not None:
                    # SCREEN DEMOTED TO CONTROL for provider-bound panes: the sweep keeps
                    # parsing (the screen is how we notice the JSONL lying) but writes NOTHING
                    # to the Conversation store — it logs a divergence warning instead. Every
                    # other pane and every other CLI keeps the full writer below, unchanged.
                    provider_pc.screen_control_check(addr, lines)
                else:
                    # Both roles, in order. User blocks are gated by ingress.is_human_turn and
                    # then reconciled by ORDINAL POSITION against what this chat already holds,
                    # so a send-box turn's on-screen echo aligns onto that turn and only
                    # genuinely new terminal input is written (source=direct_terminal).
                    # Assistant blocks keep their hash/fragment/staleness gates and their
                    # per-CLI store decision.
                    chat_history.sync_messages(pane, lines, source=kind)
            # Code/tool capture is INDEPENDENT of whether the chat parser found a complete turn on
            # THIS sweep: qwen's tool line lives in the scrollback strip, not the (often chat-empty)
            # screen, so gating it behind `if lines` meant an idle qwen pane never got swept. Run it
            # whenever the screen changed; the stores dedup so it stays idempotent for every kind.
            _sync_code_and_tools(addr, kind, cap, pane)
            _archive_watch[addr] = (act, content_hash)   # mark seen (even if empty parse) so we don't re-scan
            if act[0] is not None:
                archived.append(act[0])
        except Exception:
            continue   # never let one pane break the archive sweep
    return archived


async def _chat_history_archiver_loop() -> None:
    """Periodically run the chat-history archive sweep (gap-filler for the on-view capture).

    Interval-driven; each sweep runs in a worker thread so it never blocks the event loop. A
    short interval keeps the archive in turn order (the assistant turn is captured before the
    next user message is sent). Runs when EITHER lane is on: the screen sweep
    (``CHAT_HISTORY_ARCHIVE_ENABLED``) or the ledger consumer
    (``CHAT_HISTORY_LEDGER_CONSUMER_ENABLED``) — the consumer outlives the screen archiver's
    retirement by design. The master ``CHAT_HISTORY_ENABLED`` gates the loop itself."""
    if not getattr(config, "CHAT_HISTORY_ENABLED", True):
        return
    if not (getattr(config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
            or getattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", True)):
        return
    interval = max(2.0, float(getattr(config, "CHAT_HISTORY_ARCHIVE_INTERVAL_S", 8.0)))
    _reply_catchup.bind(asyncio.get_running_loop())
    next_sweep = time.monotonic() + interval
    while True:
        remaining = next_sweep - time.monotonic()
        if remaining > 0:
            # Between sweeps, only a reply catch-up may run (one pane pass, never the sweep):
            # the full sweep keeps its own cadence, measured from the end of the last one.
            if await _reply_catchup.wait(remaining):
                try:
                    await executors.run_background(_reply_catchup_once)
                except Exception as exc:  # noqa: BLE001
                    log.warning("reply catch-up failed (%s)", exc)
            continue
        try:
            await executors.run_background(_archive_chat_history_once)
        except Exception as exc:  # noqa: BLE001
            log.warning("chat-history archiver sweep failed (%s)", exc)
        next_sweep = time.monotonic() + interval


class _ReplyCatchup:
    """Pane ids whose finished reply is waiting for the next sweep (2026-10-25).

    A provider pane's reply reaches the stored chat only on the archive sweep's cadence, so
    ``/api/session_log/{addr}/latest_reply`` served a finished claude reply 4-8 s late — and
    HologramChat never spoke it when the operator's next message superseded it first. That GET
    stays read-only: it only REQUESTS a catch-up here, and the archiver loop runs it — the same
    ledger drain + single provider tick the close path uses (``pane_lifecycle.before_close``),
    so the stored text is byte-identical to what the sweep would have written."""

    MIN_GAP_S = 1.0     # per pane: a polling head must not turn this into a busy loop

    def __init__(self):
        self._lock = threading.Lock()
        self._pending: set = set()
        self._last: dict = {}
        self._loop = None
        self._event = None

    def bind(self, loop) -> None:
        self._loop, self._event = loop, asyncio.Event()

    def request(self, addr: str) -> bool:
        """Thread-safe; True when a catch-up was queued for ``addr``."""
        now = time.monotonic()
        with self._lock:
            if self._loop is None or now - self._last.get(addr, float("-inf")) < self.MIN_GAP_S:
                return False
            self._last[addr] = now
            self._pending.add(addr)
        try:
            self._loop.call_soon_threadsafe(self._event.set)
        except RuntimeError:        # the loop is closed (shutdown)
            return False
        return True

    async def wait(self, timeout: float) -> bool:
        try:
            await asyncio.wait_for(self._event.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        self._event.clear()
        return True

    def take(self) -> list:
        with self._lock:
            out, self._pending = sorted(self._pending), set()
        return out


_reply_catchup = _ReplyCatchup()


def request_reply_catchup(addr: str) -> bool:
    """Ask the archiver loop to bring ``addr``'s stored chat up to date now (see _ReplyCatchup)."""
    return _reply_catchup.request(str(addr or ""))


def _reply_catchup_once() -> None:
    """Run the requested pane passes: ledger drain first (user turns before replies, the
    sweep's ordering rule), then one provider tick for that pane only."""
    addrs = _reply_catchup.take()
    if not addrs or not getattr(config, "CHAT_HISTORY_ENABLED", True):
        return
    panes = holo_terminal.list_panes_rich()
    if not getattr(panes, "enumeration_ok", True):
        return
    from chat_history import ledger_consumer, provider_coordinator
    rows = {str(p.get("pane_id") or ""): p for p in panes}
    for addr in addrs:
        row = rows.get(addr)
        if row is None:
            continue
        try:
            consumer_ran = False
            if getattr(config, "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED", True):
                ledger_consumer.consume_pane(row)
                consumer_ran = True
            provider_coordinator.tick_pane(row, ledger_swept=consumer_ran)
        except Exception as exc:  # noqa: BLE001 — the next sweep still covers this pane
            log.warning("reply catch-up for %s failed (%s)", addr, exc)


# ---------------------------------------------------------------------------
# Poller — the passes
# ---------------------------------------------------------------------------
def _build_snapshot_safe() -> Optional[Dict[str, Any]]:
    """Call snapshot.build_snapshot with the lifetime singletons; degrade to None.

    build_snapshot already wraps each unit in try/except (per the contract); this
    outer guard covers a catastrophic failure. It returns None (NOT {}) so the
    poller can distinguish a genuinely empty board ({}) from a build failure and
    keep the previously-held board instead of broadcasting a full clear.
    """
    try:
        return snapshot_mod.build_snapshot(now=_now())
    except Exception as exc:
        log.warning("build_snapshot failed (%s) — keeping previous board", exc)
        return None


# THE HISTORY PASS'S ACTIVITY GATE (capacity card 2026-11-20_0001), the archiver's pre-gate applied
# to the poller: pane id -> (activity key, confirmed, first seen at). The activity key is ptyd's
# (last_activity, cols, rows). ptyd moves last_activity on every byte into or out of the PTY and a
# resize re-wraps, so while the key is unchanged the pane's ring — and every rendering of it — is
# byte-identical to the last one. The pass used to fetch the FULL stripped ring (up to 2 MB) of
# every pane on every pass and hand it to the recorder, whose quadratic delta then found nothing.
#
# A pane is skipped only once a capture the recorder REALLY ingested is known to show the ring at
# that key ("confirmed"). ``capture`` may answer from a strip memo up to ``_STRIP_TTL_S`` old, so a
# capture counts only when it was taken more than that long after a list had already reported this
# key; and only a recorder pass that ran (``sync`` returned True) counts as ingesting it. Until then
# the pane is captured exactly as before. A missing last_activity (older ptyd, unit fixtures) never
# gates.
_history_watch: Dict[str, tuple] = {}


def _history_pass() -> None:
    """Keep the capture-fallback accumulator fresh for panes with no transcript.

    Agent panes read their JSONL transcript on demand in the endpoint (the primary,
    durable feed). This pass only ingests live captures for panes that DON'T resolve
    to a transcript (shells / unresolved), so the History view still has rolling
    content for them. Read-only; degrades per-pane on any error.

    Panes that emitted nothing since a confirmed, recorded capture are not captured again
    (see ``_history_watch``): the recorder gets ``UNCHANGED`` for them and the shell
    accumulator a timestamp touch — exactly what the identical frame would have produced.
    """
    clock = phase_timing.PassClock("history_pass")
    try:
        panes = holo_terminal.list_panes_rich()
    except Exception:
        return
    listed_at = time.monotonic()
    clock.mark("list")
    now = _now().timestamp()
    live_keys: List[str] = []
    captures: Dict[str, Any] = {}   # {pane_id: capture} for the recorder.sync below (§2/§7a)
    observed: Dict[str, tuple] = {}  # pane id -> watch entry to keep IF the recorder pass runs
    gated = 0
    capture_at: Dict[str, Any] = {}  # {pane_id: its capture's read number (holo_terminal)}
    with holo_terminal.capture_tick(panes, listed_at):
        gated = _history_capture_loop(panes, listed_at, now, live_keys, captures, observed,
                                      capture_at)
    clock.mark("capture")
    # ONE recorder pass after the loop, guarded so a recorder hiccup can never kill the
    # poller (R2 — sync() is itself fully guarded; this is the belt-and-suspenders call site).
    recorded = False
    confirmed: Dict[str, tuple] = {}
    try:
        with _recorder_view():
            rec_panes, rec_captures = _hold_closing_panes(panes, captures, capture_at)
            recorded = bool(_recorder.sync(rec_panes, rec_captures, now))
            if recorded:
                _note_closing_frames_fed(rec_captures, capture_at)
                confirmed = _confirmed_observations(observed, captures, rec_captures)
    except Exception as exc:
        log.warning("recorder sync failed (%s)", exc)
    clock.mark("recorder_sync")
    for pid, entry in confirmed.items():
        _history_watch[pid] = entry
    listed = set(live_keys)
    for pid in [k for k in _history_watch if k not in listed]:
        _history_watch.pop(pid, None)
    try:
        _session_store.prune(live_keys)
    except Exception:
        pass
    try:
        holo_terminal.prune_captures(live_keys)
    except Exception:  # noqa: BLE001
        pass
    clock.finish(panes=len(live_keys), captured=len(live_keys) - gated, gated=gated)


def _recorder_view():
    """``pane_lifecycle.recorder_view()`` (or a no-op if chat_history cannot load)."""
    try:
        from chat_history import pane_lifecycle
        return pane_lifecycle.recorder_view()
    except Exception:  # noqa: BLE001 — never cost the recorder pass
        import contextlib
        return contextlib.nullcontext()


def _confirmed_observations(observed: dict, captures: dict, rec_captures: dict) -> dict:
    """The activity observations this pass may commit to ``_history_watch`` (audit rework #10).

    A pass that RAN does not mean every pane's frame was recorded: one pane's write can fail, a
    closing pane's frame can be withheld, a busy pane is not read at all. The activity gate later
    skips any pane whose watch entry matches its activity, so an observation is committed only
    when the recorder really holds this pass's frame — the pane's real frame was fed and
    ``holds_frame`` is true right after the sync — or when the pane was gated unchanged already
    (its entry is the previous one). Otherwise the watch keeps the older activity and the next
    pass reads the pane again, so a failed or deferred frame is retried. Call inside
    ``recorder_view`` right after the sync."""
    out = {}
    for pid, entry in observed.items():
        gated = captures.get(pid) is _recorder.UNCHANGED
        fed = rec_captures.get(pid) is not _recorder.UNCHANGED and pid in rec_captures
        if gated or (fed and _recorder.holds_frame(pid)):
            out[pid] = entry
    return out


def _note_closing_frames_fed(rec_captures: dict, capture_at: dict) -> None:
    """Record, for panes being closed, the read number of the frame this pass just fed — only
    when the recorder actually ingested it (``holds_frame``: its last ingest succeeded). A pass
    that RAN can still fail one pane's ingest (a write error); that frame was not recorded, so it
    must not stop the close from feeding a frame at least as new (audit rework #7)."""
    try:
        from chat_history import pane_lifecycle
    except Exception:  # noqa: BLE001
        return
    for pid, cap in rec_captures.items():
        if cap is not _recorder.UNCHANGED and pid in capture_at and _recorder.holds_frame(pid):
            pane_lifecycle.frame_fed(pid, capture_at[pid])


def _hold_closing_panes(panes, captures: dict, capture_at: Optional[dict] = None):
    """The recorder's view of this pass with every explicit close in flight held open.

    A pane being closed explicitly (``pane_lifecycle.begin_close`` .. ``end_close``) is sealed
    CLOSED by its close, AFTER its final provider read and retirement (audit rework #2). Until
    then the recorder must not seal it from ptyd's evidence (gone from the list, a dead row, or
    ptyd's closed-on-request mark), or the pane would read closed before it is archived. So for
    each such pane the recorder sees the close's captured row as still present with an
    ``UNCHANGED`` capture: nothing is appended, nothing is sealed. A pane still alive in the list
    is passed through as it is.

    A closing pane's capture that is no newer (by read number, ptyd's serve order) than the newest
    frame already fed for it, or that failed, goes to the recorder as ``UNCHANGED``: fed after the
    newer frame, the recorder would append its lines again as a repaint (audit reworks #6/#7).

    A pane its close has already SEALED (``pane_lifecycle.sealed_ids``) is dropped from the view
    with its capture (audit rework #4): this pass may have listed and captured it alive before the
    kill, and that stale row would make the recorder open a second recording of the same id. The
    caller runs this and the recorder sync inside ``pane_lifecycle.recorder_view()``, the lock the
    close seals under, so no seal lands between this filter and the sync.
    Returns ``(panes, captures)``, the originals when nothing needs holding or dropping."""
    try:
        from chat_history import pane_lifecycle
        closing = pane_lifecycle.closing_rows()
        sealed = pane_lifecycle.sealed_ids()
    except Exception:  # noqa: BLE001 — never cost the recorder pass
        return panes, captures
    listed = {row.get("pane_id") for row in panes or () if isinstance(row, dict)}
    if not closing and not (sealed & listed):
        return panes, captures
    rows = []
    present = set()
    held_captures = dict(captures)
    for row in panes or ():
        pid = row.get("pane_id") if isinstance(row, dict) else None
        if pid in sealed:
            # sealed by its explicit close after this pass listed it: a stale row (ptyd ids are
            # never reused) — never hand it to the recorder, or it would reopen the recording.
            # Checked FIRST: between its seal and end_close a pane is both sealed and closing.
            held_captures.pop(pid, None)
            continue
        if pid in closing and row.get("dead"):
            continue                    # replaced by the held row below
        if pid:
            present.add(pid)
        rows.append(row)
    for pid in list(held_captures):
        if pid in closing and pid not in sealed and held_captures[pid] is not _recorder.UNCHANGED:
            fed = pane_lifecycle.last_fed(pid)
            at = (capture_at or {}).get(pid)
            if not held_captures[pid] or at is None or (fed is not None and at <= fed):
                # an unreadable pane (failed read) or a frame no newer than the last one fed
                held_captures[pid] = _recorder.UNCHANGED
    for pid, row in closing.items():
        if pid in present or pid in sealed:
            continue
        rows.append(dict(row, pane_id=pid, dead=False))
        held_captures[pid] = _recorder.UNCHANGED
    closed_on_request = {k: v for k, v in
                         (getattr(panes, "closed_on_request", None) or {}).items()
                         if k not in closing}
    held = holo_terminal._PaneRows(rows, enumeration_ok=getattr(panes, "enumeration_ok", True),
                                   closed_on_request=closed_on_request)
    return held, held_captures


def _history_capture_loop(panes, listed_at: float, now: float, live_keys: list,
                          captures: dict, observed: dict, capture_at: Optional[dict] = None) -> int:
    """The history pass's per-pane capture loop (inside its ``capture_tick``); returns how many
    panes the activity gate skipped. ``capture_at`` gets each capture's fetch time; a pane being
    closed has its frame offered to its close (``pane_lifecycle.offer_frame``, audit rework #6)."""
    try:
        from chat_history import pane_lifecycle
    except Exception:  # noqa: BLE001
        pane_lifecycle = None
    # The kind -> screen-parser dispatcher still lives in app.py, whose other callers
    # (session_log / recordings) move to api/ in a later card. Imported at CALL time,
    # never at module import: app.py imports THIS module, so an import-time import of
    # app would be a cycle. Call-time also means a monkeypatched app._screen_parser_for
    # is still honoured here, exactly as when this pass lived in app.py.
    from app import _screen_parser_for
    gated = 0
    for p in panes:
        pid = p.get("pane_id")
        if not pid:
            continue
        live_keys.append(pid)
        act = (p.get("last_activity"), p.get("pane_width"), p.get("pane_height"))
        prev = _history_watch.get(pid)
        if act[0] is not None and prev is not None and prev[0] == act and prev[1] \
                and _recorder.holds_frame(pid):
            try:
                _parser, _src = _screen_parser_for(p.get("agent_kind"), p.get("command"))
                skip = _parser is not None or _session_store.has(pid)
            except Exception:
                skip = False
            if skip:
                captures[pid] = _recorder.UNCHANGED
                if _parser is None:
                    _session_store.touch(pid, now)
                observed[pid] = prev
                gated += 1
                continue
        try:
            capture_started = time.monotonic()
            holo_terminal.reset_capture_seq()
            # The recorder's frames are read in serve order, and never unordered: a frame without a
            # number could not be placed against a close's own read. If the pane's read lock stays
            # taken, the pass keeps waiting while the pane is being closed (decided when the wait
            # expires — a close may claim it meanwhile, audit rework #9), else it reads nothing
            # and leaves the pane as it is this pass (reworks #7-#9).
            def closing(pid=pid):
                return pane_lifecycle is not None and pane_lifecycle.is_closing(pid)
            # Counted from before the read until after its offer, so a close waits for this
            # frame before it seals (``pane_lifecycle.wait_pass_reads``).
            reading = (pane_lifecycle.pass_read(pid) if pane_lifecycle is not None
                       else contextlib.nullcontext())
            with reading:
                with holo_terminal.ordered_strip_reads(fallback=False, keep_waiting=closing):
                    cap = holo_terminal.capture(pid, scrollback=config.LIVE_PANE_SCROLLBACK)
                if holo_terminal.last_capture_busy():
                    # nothing read: the recorder keeps its frame (UNCHANGED feeds nothing), the
                    # shell accumulator and the activity watch are left for the next pass
                    captures[pid] = _recorder.UNCHANGED
                    continue
                # Collect EVERY pane's capture; the recorder records all kinds. It hands the
                # recorder only the tail the recorder uses (``recorder.frame_tail``: the last
                # RECORDER_FRAME_TAIL_LINES, trailing blanks dropped — exactly what its ingest
                # keeps), so the pass no longer carries up to 2 MB per pane to the recorder
                # (capacity card 2).
                captures[pid] = _recorder.frame_tail(cap)
                at = holo_terminal.last_capture_seq() if cap else None
                if at is holo_terminal.NO_STAMP:      # a stand-in capture() (tests): "read now"
                    at = holo_terminal.next_read_seq()
                if capture_at is not None and at is not None:
                    capture_at[pid] = at
                if pane_lifecycle is not None and cap:
                    # offered AFTER the read: a close that began before this check has its own,
                    # older-or-equal frame; one that begins after it reads a newer frame itself
                    pane_lifecycle.offer_frame(pid, captures[pid], at)
            # Phase E: agent panes are parsed from their SCREEN on demand in the endpoint (no JSONL).
            # Only NON-agent panes (shells) need the rolling capture-fallback accumulator kept fresh.
            _parser, _src = _screen_parser_for(p.get("agent_kind"), p.get("command"))
            if _parser is None:
                _session_store.ingest_capture(pid, cap, now)
            if act[0] is not None:
                # A strip memo hit is LESS than _STRIP_TTL_S older than the moment capture() was
                # called (holo_terminal serves it only while `age < _STRIP_TTL_S`), so this frame
                # provably shows the ring at `act` when the call began AT LEAST that long after a
                # list had already reported `act` — hence `>=`. With no memo (TTL 0) a capture
                # begun on the same clock reading as the list still reads after it. That case is
                # routine on Windows, where Python 3.12's monotonic clock ticks every ~15.6 ms:
                # with `>`, no first capture ever confirmed there and every unchanged pane was
                # read a second time.
                # An EMPTY capture proves nothing: capture() answers "" when ptyd's snapshot
                # failed (a 503, a timeout), so it never confirms — the pane is captured again
                # next pass, exactly as before the gate.
                seen_at = prev[2] if (prev is not None and prev[0] == act) else listed_at
                fresh = bool(cap) \
                    and capture_started - getattr(holo_terminal, "_STRIP_TTL_S", 0.0) >= seen_at
                observed[pid] = (act, fresh, seen_at)
        except Exception:
            continue
    return gated


def _pane_state_pass() -> None:
    """Advance the shared PaneState once per poll cycle, independent of browser traffic.

    Runs inside ``holo_terminal.session_scope()`` (capacity card 2026-11-20_0001): each pane's
    status helpers used to download ptyd's whole session list again (twice per pane); they now
    reuse this pass's one list. Their answers depend only on per-session constants."""
    with holo_terminal.session_scope():
        _pane_state_pass_scoped()


def _pane_state_pass_scoped() -> None:
    try:
        panes = holo_terminal.list_panes_rich()
    except Exception as exc:
        log.warning("pane-state list_panes_rich failed (%s)", exc)
        return
    listed_at = time.monotonic()
    with holo_terminal.capture_tick(panes, listed_at):   # shared reads (capacity card 2)
        live_keys = _pane_state_update_all(panes)
    try:
        _pane_state.prune(live_keys)
    except Exception:
        pass
    try:
        hermes_pane_tag_mod.prune(live_keys)
    except Exception:  # noqa: BLE001
        pass


def _pane_state_update_all(panes) -> List[str]:
    """Advance every listed pane's PaneState (and the Hermes tag sweep); returns the live keys."""
    now_ts = _now().timestamp()
    live_keys: List[str] = []
    for p in panes:
        key = p.get("pane_id") or p.get("addr")
        if not key:
            continue
        live_keys.append(key)
        try:
            _pane_state.update(
                key, now_ts, dead=bool(p.get("dead")), kind=(p.get("agent_kind") or "")
            )
        except Exception as exc:
            log.warning("pane-state update failed for %s (%s)", key, exc)
        # HERMES SCREEN SWEEP: the status footer names the model/alias the pane runs (the
        # LOCAL LLM tag follows a /model switch from it) and the approval panel is what /talk
        # points at. One visible-screen read per live Hermes pane per poll; never raises.
        if (p.get("agent_kind") or "") == "hermes" and not p.get("dead"):
            try:
                hermes_pane_tag_mod.observe(key, holo_terminal.capture(key) or "")
            except Exception as exc:  # noqa: BLE001
                log.warning("hermes tag sweep failed for %s (%s)", key, exc)
    return live_keys


def gather_panes() -> list[PaneSnapshot]:
    """Build the loop engine's live pane view from ptyd rows plus per-pane visual state."""
    snapshots: list[PaneSnapshot] = []
    # Registered role panes of LIVE crew/train/Space Hub runs. This is the authoritative half of
    # the loop engine's ownership guard — cwd alone misses a role pane running outside a worktree
    # (a sandbox/arena/local workspace), which would then be auto-enrolled and nudged even though
    # its own engine is driving it. TTL-cached and best-effort (empty on any registry error).
    try:
        from loop_engine import ownership as loop_engine_ownership
        owners = loop_engine_ownership.owned_pane_ids()
    except Exception:  # noqa: BLE001 — never let ownership lookup break the pane view
        owners = {}
    for row in holo_terminal.list_panes_rich():
        pane_id = str(row.get("pane_id") or row.get("addr") or "")
        if not pane_id:
            continue
        snapshots.append(PaneSnapshot(
            pane_id=pane_id,
            dead=bool(row.get("dead")),
            visual_state=_pane_state.visual_state(pane_id) or "idle",
            command=str(row.get("command") or ""),
            agent_kind=str(row.get("agent_kind") or ""),
            # cwd feeds the loop engine's OWNERSHIP guard: a pane whose working directory is a
            # crew/train worktree is driven by that run's own engine and must not be auto-enrolled
            # (loop_engine.enrollment.owner_of).
            cwd=str(row.get("cwd") or ""),
            owned_by=owners.get(pane_id, ""),
        ))
    return snapshots


# ---------------------------------------------------------------------------
# Poller — the loop
# ---------------------------------------------------------------------------
async def _poll_once() -> None:
    """Rebuild the snapshot, diff vs the held board, broadcast deltas."""
    try:
        await executors.run_background(_pane_state_pass)
    except Exception as exc:
        log.warning("pane-state pass failed (%s)", exc)
    # build_snapshot does blocking file + ptyd I/O; run it off the event loop.
    new_units = await executors.run_background(_build_snapshot_safe)
    # Refresh the History-view feed off the event loop too (never blocks the poller).
    try:
        await executors.run_background(_history_pass)
    except Exception as exc:
        log.warning("history pass failed (%s)", exc)
    if new_units is None:
        # build failed catastrophically — keep the previously-held board intact
        return
    if not new_units and not _board.units:
        # nothing now and nothing before — nothing to broadcast
        return
    async with _board._lock:
        old_units = _board.units
        try:
            deltas = snapshot_mod.diff(old_units, new_units)
        except Exception as exc:
            log.warning("diff failed (%s) — replacing board without deltas", exc)
            deltas = []
        _board.units = new_units
        _board.generated_at = _iso_now()
    for delta in deltas:
        try:
            await _board.broadcast(delta)
        except Exception:
            continue


async def _poller_loop() -> None:
    """Background task: poll panes/files via holo_terminal every config.HOLO_TERMINAL_POLL_S forever."""
    log.info("poller started (every %.1fs)", config.HOLO_TERMINAL_POLL_S)
    # Prime the board once immediately so the first WS/HTTP client gets data.
    try:
        await _poll_once()
    except Exception as exc:
        log.warning("initial poll failed (%s)", exc)
    while True:
        try:
            await asyncio.sleep(config.HOLO_TERMINAL_POLL_S)
            await _poll_once()
        except asyncio.CancelledError:
            log.info("poller cancelled")
            raise
        except Exception as exc:  # never let the loop die
            log.warning("poll cycle error (%s)", exc)


# ---------------------------------------------------------------------------
# Crew boot auto-resume
# ---------------------------------------------------------------------------
async def _crew_autoresume() -> None:
    """Boot auto-resume (feature 2, §7c): once at startup, reconstruct each still-running
    crew's registry/abort/close/UI bindings (crew.service.resume).

    The crew engines loop live in THIS process; an obs restart kills them (2026-06-12: two
    live crews orphaned). resume() sends no keystrokes itself (R9) and no engine is
    auto-driven — the operator runs send_pair manually when they judge it safe. Imports are
    lazy like the other crew call sites. Every per-crew step is isolated so one bad crew
    never blocks boot."""
    if not config.CREW_AUTORESUME:
        return
    try:
        from crew import get_registry, manifest as _manifest
    except Exception as exc:  # noqa: BLE001
        log.warning("crew auto-resume: crew package import failed (%s)", exc)
        return
    # Wait for ptyd to be reachable (its sessions are how we tell a crew still has live panes).
    # Bounded to CREW_AUTORESUME_PTYD_WAIT_S (~15s); on timeout we warn once and abort the task
    # (a later manual send_pair still works — R10).
    deadline = time.monotonic() + config.CREW_AUTORESUME_PTYD_WAIT_S
    while time.monotonic() < deadline:
        try:
            if (await asyncio.to_thread(holo_terminal.ptyd_client.health)).get("ok"):
                break
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(1.0)
    else:
        log.warning("crew auto-resume: ptyd not reachable within %.0fs — skipping",
                    config.CREW_AUTORESUME_PTYD_WAIT_S)
        return
    try:
        sessions = await asyncio.to_thread(holo_terminal.ptyd_client.list_sessions)
        live = {s.get("id") for s in (sessions or []) if s.get("id")}
    except Exception as exc:  # noqa: BLE001
        log.warning("crew auto-resume: could not list ptyd sessions (%s)", exc)
        return
    reg = get_registry()
    try:
        crews = await asyncio.to_thread(_manifest.list_crews)
    except Exception as exc:  # noqa: BLE001
        log.warning("crew auto-resume: could not list crews (%s)", exc)
        return
    for cid in crews:
        try:
            st = await asyncio.to_thread(_manifest.read_crew_md, cid)
            if st is None or st.status != "running":
                continue
            if not any(m.pane_id in live for m in st.members.values()):
                log.info("crew %s status=running but no live panes — left untouched", cid)
                continue
            res = await reg.resume(cid)
            log.info("crew %s reconstructed after restart (resumed=%s)", cid,
                     res.get("resumed"))
        except Exception as exc:  # noqa: BLE001 — one bad crew never blocks the rest (§10)
            log.warning("crew auto-resume: crew %s failed (%s)", cid, exc)
