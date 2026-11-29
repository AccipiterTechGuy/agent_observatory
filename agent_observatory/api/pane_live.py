"""api.pane_live — OBSERVING a live pane: what is this terminal saying?

Moved VERBATIM out of ``app.py`` (A11 / card step 17a, the last Track-A card of the
architecture refactor). ``app.py`` re-exports every name below under its original
spelling, so existing ``app.<name>`` call sites keep working unchanged. Mount with::

    from api.pane_live import pane_live_router
    app.include_router(pane_live_router)

The ONE category here is READING a live PTY pane — all read-only, all degrading to an
empty payload (a bad/dead pane never yields a 500):

  * ``GET /api/pane/{addr}``                       — a fresh screen capture
  * ``GET /api/session_log/{addr}``                — the Conversation/History feed
  * ``GET /api/session_log/{addr}/latest_reply``   — the complete latest reply (TTS)
  * ``GET /api/pane/{addr}/input_log``             — committed human input (ptyd ledger)
  * ``GET /api/pane/{addr}/changes``               — the git changes this pane made
  * ``GET /api/pane/{addr}/tool_calls``            — the stored tool-call log
  * ``GET /api/pane/{addr}/code_history``          — the stored code-change log
  * ``GET /api/pane/{addr}/prompt``                — the on-screen choice menu
  * ``GET /api/closed/session_history/{sid}``      — a CLOSED pane's parsed history
  * ``GET /api/closed/session_topics?sids=…``      — those sessions' row topic + name
  * ``GET /api/closed/session_counts?sids=…``      — those sessions' store badge counts
  * ``GET /api/closed/session_store_file/{sid}``   — ⬇ the raw store file for one kind
  * ``GET /api/terminals``                         — every live pane, enriched

ACTING on a pane (send / stop / close / spawn) is the other half of the same noun and
lives in ``api/pane_actions.py`` — the card's sanctioned 17a/17b split, taken because the
combined module was ~1,210 lines, over §0's per-module ceiling.

STILL READ-ONLY inside the self-check's scanned set (``api/`` is scanned since A1): the
only ``open()`` here is mode ``"r"``, and the on-view chat capture is delegated to the
``chat_history`` sibling package, which owns that write (outside ``observatory/``).

Two module-level names are the LIVE bindings the handlers read, so a test that needs to
redirect them must patch ``api.pane_live`` (a patch on the ``app.py`` re-export would not
reach the handlers): ``_convo_from_history`` and ``_session_log_chat_sig``. The caches
(``_CONVO_CACHE``, ``_PTY_PARSE_CACHE``) are re-exported as the SAME objects, so
``app._CONVO_CACHE.clear()`` still reaches the live cache. (The stamps-aware twin
``_convo_from_history_with_turns`` shares ``_CONVO_CACHE`` — patch ``_convo_from_history``
for the lines lane; the stamps then simply align to whatever the real store yields, or to
nothing when the store is empty.)
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, List

from fastapi import APIRouter, Body
from fastapi.responses import FileResponse, JSONResponse, Response

from common import phase_timing
from runtime import executors as _executors
from observatory import config
from observatory import holo_terminal
from observatory import transcript as transcript_mod
from observatory import changes as changes_mod
from observatory import pane_owner_tags
from observatory import antigravity_transcript as antigravity_transcript_mod
from observatory import claude_transcript as claude_transcript_mod
from observatory import codex_transcript as codex_transcript_mod
from observatory import grok_transcript as grok_transcript_mod
from observatory import hermes_transcript as hermes_transcript_mod
from observatory import hermes_pane_tag
from observatory import kimi_transcript as kimi_transcript_mod
from observatory import opencode_screen as opencode_screen_mod
from observatory import qwen_transcript as qwen_transcript_mod
from observatory import wavefront_transcript as wavefront_transcript_mod
# The pane recorder is a SIBLING package (like crew/): it owns ALL of its filesystem
# writes, so importing it + calling its functions adds ZERO write-AST to this read-only
# module. The startup self-check never scans recorder/.
from recorder import store as _recorder
from loop_engine import enrollment as loop_engine_enrollment
from loop_engine import settings as loop_engine_settings
from loop_engine.models import PaneSnapshot as _LoopPaneSnapshot
# The recordings page owns the per-kind screen parser + the recorded-capture parse (A10);
# the session-log lanes below are their other caller (shared, never copied).
from api.recordings import _screen_parser_for, _parse_recorded
from runtime.state import _board, _pane_state, _session_store, _now, _iso_now
from observatory.transcript_merge import (
    _transcript_turns,
    _compact_turns,
    _flatten_turns,
    _norm_ws,
    _grok_clean_convo,
    _antigravity_clean_convo,
    _remember_hermes_transcript,
    _cached_hermes_transcript,
    _hermes_recorder_salvage,
)

log = logging.getLogger("agent_observatory")

pane_live_router = APIRouter()


# Chat-history writes serialize on one global lock (chat_history._LOCK) and are a pure side-effect
# of viewing a pane — they must NOT sit on the request's critical path or the shared request thread
# pool. Awaiting the on-view sync there meant every /api/session_log for a claude/codex pane blocked
# on that lock, and under multiple browser tabs the shared pool filled with lock-waiting workers so
# EVERY pane's request (even a no-op qwen sync) starved — 10-20s renders. Run chat writes on their
# OWN single worker (their natural model, since they serialize anyway), fire-and-forget, with
# per-pane in-flight dedup so a slow writer can't build an unbounded queue. The background archive
# sweep is the authoritative capture, so a skipped on-view sync loses nothing.
import threading as _threading
from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor
_CHAT_WRITE_POOL = _ThreadPoolExecutor(max_workers=1, thread_name_prefix="chat-write")
_chat_write_inflight: set = set()
_chat_write_guard = _threading.Lock()

# Capture-based transcript parse cache, keyed by the capture CONTENT. A full-screen TUI's PTY ring
# (qwen/antigravity/grok/hermes …) can be ~1 MB / tens of thousands of lines; an idle pane's ring is
# static, so re-parsing it on every ~1.6s poll is pure waste — and the parse is CPU-bound, so under
# multiple tabs it serializes other requests behind the GIL (the qwen "30s render"). Hashing the
# capture is far cheaper than the parse, so an unchanged screen returns its prior parse for free.
_PTY_PARSE_CACHE: dict = {}
_PTY_PARSE_CACHE_MAX = 12

# Live Conversation view, sourced from the accumulated screen-driven chat_history (the FULL two-sided
# conversation, not the on-screen tail). addr -> ((chat_id, (mtime_ns, size)), marker_lines, turns,
# marker_suppression).
# We re-parse the chat file ONLY when its (mtime, size) changes — an unchanged chat is one stat(), so
# flipping between panes never re-parses and never lags. The key carries the chat_id too, so a reused
# pane address that remaps to a new chat invalidates immediately (always the CORRECT pane's history).
# ``turns`` is the parallel per-turn stamp array from chat_history.conversation_markers_with_turns
# (indices into marker_lines — the "when said" chips' data).
_CONVO_CACHE: dict = {}
_CONVO_CACHE_MAX = 32

#: Serialised /api/session_log response bodies, keyed by the full SESSIONLOG key + tail — see the
#: arming site in api_session_log. A hit means the pane AND the store are both unchanged, so the
#: body is byte-identical to what a rebuild would emit; it only skips the json.dumps of an
#: up-to-4000-line tail on the page's 1.6s poll.
_RESP_BODY_CACHE: dict = {}
_RESP_BODY_CACHE_MAX = 8

# Cheap detached-tile frames for /api/terminals. The key's activity clock advances on every PTY
# byte, so an unchanged pane skips render="screen" entirely. This cache is deliberately separate
# from the heavyweight scrollback reconstruction caches: a browser grid must never make the 2 MB
# history/pyte path part of its poll cadence.
_PANE_SCREEN_CACHE: "OrderedDict[tuple[str, Any], str]" = OrderedDict()
_PANE_SCREEN_CACHE_MAX = 48
_pane_screen_cache_guard = _threading.Lock()


def _requested_screen_ids(raw: str) -> set[str]:
    """Parse the optional comma-separated detached pane ids, bounded before any capture work."""
    if not isinstance(raw, str) or not raw:
        return set()
    parts = [piece.strip() for piece in raw.split(",") if piece.strip()]
    return set(list(dict.fromkeys(parts))[:48])


def _screen_tails_for(panes: List[dict], requested: set[str]) -> dict[str, str]:
    """Render only this tab's detached panes and reuse unchanged activity-keyed frames."""
    by_id = {str(p.get("pane_id") or ""): p for p in panes if p.get("pane_id")}
    listed_ids = set(by_id)
    with _pane_screen_cache_guard:
        for key in list(_PANE_SCREEN_CACHE):
            if key[0] not in listed_ids:
                _PANE_SCREEN_CACHE.pop(key, None)

    out: dict[str, str] = {}
    for pane_id in requested & listed_ids:
        pane = by_id[pane_id]
        key = (pane_id, pane.get("last_activity"))
        with _pane_screen_cache_guard:
            hit = _PANE_SCREEN_CACHE.get(key)
            if hit is not None:
                _PANE_SCREEN_CACHE.move_to_end(key)
                out[pane_id] = hit
                continue
        try:
            # scrollback=None is holo_terminal's render="screen" branch. It remains available for
            # retained alive=false rows, unlike the reconstructed scrollback endpoint's live gate.
            frame = holo_terminal.capture(
                pane_id, lines=config.PANE_SPAWN_ROWS, scrollback=None) or ""
        except Exception as exc:  # noqa: BLE001 — a missing/dead pane gets the paused marker only
            log.warning("detached screen render failed for %s (%s)", pane_id, exc)
            frame = ""
        with _pane_screen_cache_guard:
            # Activity changed: keep only the newest frame for this pane, then enforce the global cap.
            for old_key in [old for old in _PANE_SCREEN_CACHE if old[0] == pane_id]:
                _PANE_SCREEN_CACHE.pop(old_key, None)
            _PANE_SCREEN_CACHE[key] = frame
            while len(_PANE_SCREEN_CACHE) > _PANE_SCREEN_CACHE_MAX:
                _PANE_SCREEN_CACHE.popitem(last=False)
        out[pane_id] = frame
    return out


def _convo_from_history_with_turns(addr: str, *, suppression_stats=None) -> "tuple[list, list]":
    """(marker lines, per-turn stamps) for an agent pane from its chat_history file, change-gated
    + cached — the stamps-aware twin of ``_convo_from_history``.

    Returns ``([], [])`` when the pane has no chat yet (caller falls back to the live screen parse).
    ``suppression_stats`` is an optional additive output carrying any compaction already performed
    by the marker reader; the established two-tuple return stays unchanged. Pure read — never mints
    a chat (uses chat_history.lookup_chat_id), so a GET stays side-effect-free.
    """
    if suppression_stats is not None:
        suppression_stats.clear()
    try:
        from chat_history import store as ch
        pane = ch.resolve_pane(addr)
        chat_id = ch.lookup_chat_id(pane)          # read-only, identity-correct mapping
        if not chat_id:
            return [], []
        key = (chat_id, ch.chat_stat(chat_id))
        cached = _CONVO_CACHE.get(addr)
        if cached is not None and cached[0] == key:
            if suppression_stats is not None and len(cached) > 3:
                saved = cached[3] or {}
                suppression_stats["count"] = int(saved.get("count") or 0)
                suppression_stats["reasons"] = dict(saved.get("reasons") or {})
            return cached[1], cached[2]            # file unchanged → reuse (no re-parse)
        marker_suppression: dict = {}
        lines, turns = ch.conversation_markers_with_turns(
            chat_id, max_lines=getattr(config, "SESSION_LOG_MAX_LINES", 5000),
            suppression_stats=marker_suppression)
        if len(_CONVO_CACHE) >= _CONVO_CACHE_MAX:
            _CONVO_CACHE.clear()
        _CONVO_CACHE[addr] = (key, lines, turns, marker_suppression)
        if suppression_stats is not None:
            suppression_stats["count"] = int(marker_suppression.get("count") or 0)
            suppression_stats["reasons"] = dict(marker_suppression.get("reasons") or {})
        return lines, turns
    except Exception as exc:  # never let the history source break the Conversation view
        log.warning("_convo_from_history_with_turns(%s) failed (%s)", addr, exc)
        return [], []


def _convo_from_history(addr: str) -> list:
    """Marker-line conversation for an agent pane from its chat_history file, change-gated + cached.

    Returns ``[]`` when the pane has no chat yet (caller falls back to the live screen parse). Pure
    read — never mints a chat (uses chat_history.lookup_chat_id), so a GET stays side-effect-free.
    Thin ``lines``-only wrapper over ``_convo_from_history_with_turns``.
    """
    return _convo_from_history_with_turns(addr)[0]


def _align_turns_to_lines(lines: List[str], md_lines: List[str], md_turns: List[dict],
                          kind: str) -> list:
    """Re-derive the per-turn stamps + ingress provenance for the FINAL served marker stream.

    ``md_turns`` index into ``md_lines`` (the raw ``conversation_markers`` stream), but the
    serve-time hygiene below — the grok/antigravity chrome cleans and ``_compact_turns`` — can
    DROP a turn or MERGE it into an earlier one, which would shift every later index. Those
    transforms preserve turn ORDER and a merge's surviving body is verbatim one of the merged
    inputs', so match each final turn back to its stored turn by ``(role, whitespace-normalized
    body)``: exact for unmerged turns, order-stable for repeats (FIFO per body — two identical
    replies keep their own stamps in order), and simply ABSENT for anything unmatched (a turn
    without a stamp renders no chip — never a WRONG stamp). For grok/antigravity the stored
    assistant bodies are keyed AFTER the same chrome strip the serve-time clean applied, so a
    chrome-stripped survivor still keys.
    """
    if not md_turns or not lines:
        return []
    chrome = None
    if kind == "grok":
        chrome = grok_transcript_mod._is_chrome
    elif kind == "antigravity":
        chrome = antigravity_transcript_mod._is_chrome
    # 1) key the STORED turns: (role, normalized body) -> FIFO of stamps, in stream order.
    queues: dict = {}
    for k, entry in enumerate(md_turns):
        i = entry.get("i")
        if not isinstance(i, int) or i < 0 or i >= len(md_lines):
            continue
        end = md_turns[k + 1].get("i", len(md_lines)) if k + 1 < len(md_turns) else len(md_lines)
        body_lines = [str(ln) for ln in md_lines[i + 1:end]]
        if chrome is not None and entry.get("role") == "assistant":
            body_lines = [ln for ln in body_lines
                          if not (ln.strip() and chrome(ln.strip()))]
        body = _norm_ws("\n".join(body_lines))
        if body:                                # a chrome-only turn is dropped at serve — unmatchable
            # The stamp AND the user turn's ingress provenance travel together, so a re-aligned
            # turn keeps both or neither — a turn can never show one render's time next to
            # another's source.
            queues.setdefault((entry.get("role"), body), []).append(
                (entry.get("ts"), entry.get("source"), entry.get("input_seq")))
    # 2) walk the FINAL stream: each marker's stamp is the next unconsumed stored stamp with the
    #    same (role, body) — merges consumed theirs, so the survivor shows the stamp of the exact
    #    render being displayed (the longer/complete body).
    out: list = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        role = "user" if ln == _USER_MARK else "assistant" if ln == _ASST_MARK else None
        if role is None:
            i += 1
            continue
        j = i + 1
        while j < n and lines[j] != _USER_MARK and lines[j] != _ASST_MARK:
            j += 1
        q = queues.get((role, _norm_ws("\n".join(str(x) for x in lines[i + 1:j]))))
        if q:
            ts, src, input_seq = q.pop(0)
            entry = {"i": i, "role": role, "ts": ts}
            if src:
                entry["source"] = src
            if input_seq is not None:
                entry["input_seq"] = input_seq
            out.append(entry)
        i = j
    return out


def _turn_meta_for_lines(lines: List[str], turns: List[dict]) -> List[dict]:
    """Metadata parallel to ``_transcript_turns(lines)``, matched by marker-line index.

    The compactor needs provider identity and user-turn ownership beside each parsed turn, while
    its long-established public shape remains ``List[List[str]]``.  Missing metadata stays an empty
    dict at that exact position — never shift a later identity onto the wrong text.
    """
    by_i = {entry.get("i"): entry for entry in (turns or [])
            if isinstance(entry, dict) and isinstance(entry.get("i"), int)}
    out: List[dict] = []
    for i, line in enumerate(lines or []):
        if line not in (_USER_MARK, _ASST_MARK):
            continue
        expected = "user" if line == _USER_MARK else "assistant"
        entry = by_i.get(i)
        out.append(dict(entry) if entry and entry.get("role") == expected else {})
    return out


def _provider_alignment_for(addr: str) -> dict:
    """The served chat's durable reply→prompt alignment, or ``{}`` on any doubt.

    Read-only (``lookup_chat_id`` never mints), same resolution the serve itself uses. The map
    is the identity sidecar's record of which committed ledger turn each written provider reply
    was aligned to — written with the section, so it can never describe a reply the file does
    not hold."""
    try:
        from chat_history import store as ch
        chat_id = ch.lookup_chat_id(ch.resolve_pane(addr))
        return ch.provider_turn_alignment(chat_id) if chat_id else {}
    except Exception:  # noqa: BLE001 — a display join must never break the serve
        return {}


def _order_provider_conversation(lines: List[str], turns: List[dict],
                                 alignment: dict) -> "tuple[list, list]":
    """Pair identified provider replies with their OWN ledger prompts, for DISPLAY only.

    The durable markdown is append-only evidence: a provider reply is written when its group
    settles, so a fast follow-up prompt lands in the file BEFORE the earlier reply, and the
    served stream inherited that write order (user, user, assistant, assistant — with the
    reply's provider-record stamp older than the later prompt's write-time stamp). The fix
    pairs by IDENTITY, never by position: user sections carry ``<door>#<ledger seq>`` and
    assistant sections ``provider_<cli>#<turn seq>``, and ``alignment`` — the coordinator's
    own record, durable in the store's identity sidecar — names the ledger seq each turn seq
    answered. Prompts are served in submit (ledger seq) order, each reply directly under the
    prompt it was aligned to, and a prompt with NO reply renders alone, shifting nothing.

    The posture is all-or-nothing, and the failure direction is the durable order: any turn
    without full identity (a legacy section, a screen-swept assistant, a mixed-provenance
    stream, a max-lines cut that begins inside a turn body, a reply whose aligned prompt is not
    in the served stream, or two replies claiming one prompt) returns the inputs UNTOUCHED —
    this view never invents a position. Repeated provider turn ids are continuation sections of
    one logical reply and stay together in file order. A reply stamp that predates its paired
    prompt is clamped in the parallel DISPLAY metadata only; the durable section heading keeps
    its exact bytes. A normally interleaved stream rebuilds to the identical arrays and the
    ORIGINAL objects are returned.
    """
    if not lines or not turns or not alignment:
        return lines, turns

    marker_positions = [i for i, line in enumerate(lines)
                        if line in (_USER_MARK, _ASST_MARK)]
    if not marker_positions or marker_positions[0] != 0 or len(marker_positions) != len(turns):
        return lines, turns
    by_i = {entry.get("i"): entry for entry in turns
            if isinstance(entry, dict) and isinstance(entry.get("i"), int)}
    if len(by_i) != len(marker_positions) or any(i not in by_i for i in marker_positions):
        return lines, turns

    users: dict = {}        # ledger input_seq -> block (both doors share one seq space)
    assistants: dict = {}   # provider turn_seq -> [sections], in file order
    provider = None
    for pos, start in enumerate(marker_positions):
        end = marker_positions[pos + 1] if pos + 1 < len(marker_positions) else len(lines)
        meta = by_i[start]
        role = "user" if lines[start] == _USER_MARK else "assistant"
        if meta.get("role") != role:
            return lines, turns
        source = str(meta.get("source") or "")
        seq = meta.get("input_seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            return lines, turns
        block = {"lines": lines[start:end], "meta": meta}
        if role == "user":
            if source not in ("observatory_sendbox", "direct_terminal") or seq < 1 \
                    or seq in users:
                return lines, turns
            users[seq] = block
        else:
            if not source.startswith("provider_") or seq < 0:
                return lines, turns
            if provider is None:
                provider = source
            elif source != provider:
                return lines, turns     # a mixed-provider stream is never re-paired by guess
            assistants.setdefault(seq, []).append(block)
    if provider is None or not assistants:
        return lines, turns

    # The pairing itself. Every served reply must resolve through the durable alignment to a
    # SERVED prompt, the recorded door must equal that prompt section's own, and one prompt
    # authorizes at most one reply group — else the stream is served exactly as stored.
    paired: dict = {}       # ledger input_seq -> provider turn_seq
    for turn_seq in assistants:
        owner = alignment.get(turn_seq)
        if not isinstance(owner, dict):
            return lines, turns
        owner_seq = owner.get("input_seq")
        if not isinstance(owner_seq, int) or isinstance(owner_seq, bool) \
                or owner_seq not in users or owner_seq in paired:
            return lines, turns
        owner_source = str(owner.get("input_source") or "")
        if owner_source and owner_source != str(users[owner_seq]["meta"].get("source") or ""):
            return lines, turns
        paired[owner_seq] = turn_seq

    out_lines: List[str] = []
    out_turns: List[dict] = []

    def _emit(block, owner=None):
        meta = dict(block["meta"])
        meta["i"] = len(out_lines)
        if owner is not None:
            # A reply is never DISPLAYED older than the prompt it answers. Store labels begin
            # with sortable local wall time (YYYY-MM-DD HH:MM:SS) — compare only that canonical
            # portion; a malformed historical label stays exactly as stored.
            assistant_ts = str(meta.get("ts") or "")
            owner_ts = str(owner["meta"].get("ts") or "")
            if len(assistant_ts) >= 19 and len(owner_ts) >= 19 \
                    and assistant_ts[:19] < owner_ts[:19]:
                meta["ts"] = owner["meta"].get("ts")
        out_turns.append(meta)
        out_lines.extend(block["lines"])

    for seq in sorted(users):
        user = users[seq]
        _emit(user)
        turn_seq = paired.get(seq)
        if turn_seq is not None:
            for block in assistants[turn_seq]:
                _emit(block, owner=user)

    if out_lines == lines and out_turns == turns:
        return lines, turns
    return out_lines, out_turns


def _live_colour_convo(addr: str, kind: str) -> "list | None":
    """The LIVE Conversation for a colour-validated pane (claude/opencode), re-derived from the RAW
    RING by COLOUR — the on-demand path this card adds. Returns the ``❯ user`` / ``● assistant``
    marker stream when the live capture carries colour, or ``None`` — the caller's cue to fall back
    to the stored/shape path byte-for-byte — for an unsupported kind, a pane with no live ring
    (ptyd down / pyte missing / a closed pane), or a capture with no colour.

    NEVER on the ~8s archive sweep. The colour modules are reached through the ``colour_reparse``
    sibling on purpose: the never-on-the-sweep contract's ``api/`` scan forbids their module names
    here.

    THROTTLED per pane: the ~0.26s pyte colour render otherwise ran on EVERY Conversation poll —
    ~60% of a core during an active run watched in a browser (2026-07-21). The stripped capture is
    already TTL-memoized (~``OBS_STRIP_CACHE_TTL_S``), so its bytes are a free change-signature:
    unchanged bytes reuse the last colour result. That caps the render to at most once per strip-TTL
    for a BUSY pane and to a SINGLE render for an idle one, while the view stays visually current (a
    live pane's ≤2s staleness is imperceptible). The cache is a plain dict — one small entry per live
    pane — cleared wholesale past a soft ceiling; correctness never depends on it (a miss just
    re-renders)."""
    try:
        from colour_reparse import reparse_conversation
        strip = holo_terminal.capture(addr)                     # TTL-memoized → cheap change-signature
        sig = (kind, len(strip), hash(strip))
        hit = _colour_convo_cache.get(addr)
        if hit is not None and hit[0] == sig:
            return hit[1]
        result = reparse_conversation(addr, kind, include_tools=False)
        if len(_colour_convo_cache) > 128:                      # soft cap — this never grows unbounded
            _colour_convo_cache.clear()
        _colour_convo_cache[addr] = (sig, result)
        return result
    except Exception as exc:  # never let the colour path break the Conversation view
        log.warning("_live_colour_convo(%s) failed (%s)", addr, exc)
        return None


#: Per-pane throttle for the colour Conversation render — ``addr -> (strip-signature, result)``.
_colour_convo_cache: dict = {}


def _sendbox_driven_chat(addr: str) -> bool:
    """True when this pane maps to a chat the obs SEND BOX drove (``sendbox_seen`` — the durable
    frontmatter proof set only by the send route).

    The SINGLE-SOURCE view rule (2026-07-24): wherever a send-box-driven chat maps, the clean
    durable ``.md`` IS the Conversation view (``_convo_from_history``) — it is already the
    strip+overlay-finished transcript (send-box user turns + assistant-only sweep), so no view
    lane re-parses PTY user rows for it. This is the gate that widens the history-kind scope to
    ANY send-box-driven pane (hermes/wavefront/a kind-detection miss). Read-only + cheap: a
    registry lookup (never mints) + the cached frontmatter flag. False on any error."""
    try:
        from chat_history import store as ch
        chat_id = ch.lookup_chat_id(ch.resolve_pane(addr))   # READ-ONLY, never mints a chat
        return bool(chat_id) and ch.sendbox_seen(chat_id)
    except Exception:
        return False


def _chat_file_path(addr: str) -> "str | None":
    """The chat .md path a store-served Conversation came from — the response's provenance field.

    Read-only (registry lookup, never mints) and reached ONLY on a store-served build, which the
    SESSIONLOG change-gate caches — so an unchanged-file poll never pays for it. ``None`` on any
    error: provenance must never break the view."""
    try:
        from chat_history import store as ch
        chat_id = ch.lookup_chat_id(ch.resolve_pane(addr))   # READ-ONLY, never mints a chat
        if not chat_id:
            return None
        path = ch.chat_file(chat_id)
        return str(path) if path is not None else None
    except Exception:
        return None


def _provider_source_info(addr: str) -> dict:
    """The pane's Conversation transcript-source triple, always present in the payload.

    ``requested_source`` / ``effective_source`` / ``fallback_reason`` — the card's visibility
    mandate: a provider-bound pane says so, a fallback says WHY, and a health-stopped pane
    carries its diagnostic under ``provider_health``. Every pane NOT in the provider registry —
    hand-started panes, ``--resume``d sessions, other CLIs, panes spawned under the "screen"
    setting — reads screen/screen/"" (labelled, not silent). Read-only; never breaks the view.
    """
    info = {"requested_source": "screen", "effective_source": "screen", "fallback_reason": ""}
    try:
        from chat_history import provider_session_registry as _psr
        rec = _psr.lookup(addr)
    except Exception:
        return info
    if not rec:
        return info
    info["requested_source"] = rec.get("requested_source") or "screen"
    info["effective_source"] = rec.get("effective_source") or "screen"
    info["fallback_reason"] = rec.get("fallback_reason") or ""
    if rec.get("binding_pending_reason") and not rec.get("transcript_path"):
        # An UNBOUND provider pane says why it is still waiting (the 2026-08-15 kimi mis-bind
        # card's visible-pending mandate) — e.g. `binding_pending:candidates=2,awaiting
        # distinctive prompt`. Absent once bound or fallen back: the terminal fields own those.
        info["binding_pending_reason"] = str(rec["binding_pending_reason"])
    if rec.get("hold_reason"):
        # A BOUND pane serving less than the provider records hold (the 2026-08-16 codex
        # reply-loss card's visible-hold mandate) — e.g. `reply_held:1 settled turn(s) not
        # written; turn=5,reason=no_ledger_user_turn,prompt='…'`. The refusal is correct; the
        # silence around it was the defect. Retired by the coordinator the moment it writes.
        info["hold_reason"] = str(rec["hold_reason"])
    health = rec.get("health") or {}
    if health.get("stopped"):
        info["provider_health"] = {"stopped": True,
                                   "diagnostic": health.get("diagnostic") or ""}
    return info


def _session_log_chat_sig(addr: str):
    """The stored chat file's (chat_id, stat) for ``addr``, or None.

    Besides the live capture, the Conversation build for a history-kind reads the STORED chat file —
    which the BACKGROUND archive sweep appends to every ~8s with NO new PTY write. So pane_sig
    (last_activity, ring_bytes) alone is an INCOMPLETE change-signal for /api/session_log: an idle
    history-kind pane whose reply the sweep just stored keeps a FROZEN sig, and the perf gate would
    serve the pre-store build until the next PTY repaint (~1 min) or a page remount — the
    "antigravity reply only shows after a minute / after I navigate away and back" bug. Folding this
    into the cache key makes a sweep write invalidate the gate immediately. Read-only + cheap:
    a registry lookup (never mints) + one stat()."""
    try:
        from chat_history import store as ch
        chat_id = ch.lookup_chat_id(ch.resolve_pane(addr))   # READ-ONLY, never mints a chat
        if not chat_id:
            return None
        return (chat_id, ch.chat_stat(chat_id))
    except Exception:
        return None


def _cached_pty_parse(pkind, parser, cap_lines, include_tools):
    """Parse capture lines via ``parser`` but reuse the result when the capture is unchanged."""
    key = None
    try:
        h = hashlib.sha1("\n".join(cap_lines).encode("utf-8", "replace")).hexdigest()
        key = (pkind, h, include_tools)
        hit = _PTY_PARSE_CACHE.get(key)
        if hit is not None:
            return hit
    except Exception:
        key = None
    out = parser(cap_lines, include_tools=include_tools)
    if key is not None:
        if len(_PTY_PARSE_CACHE) >= _PTY_PARSE_CACHE_MAX:
            try:
                del _PTY_PARSE_CACHE[next(iter(_PTY_PARSE_CACHE))]
            except (StopIteration, KeyError):
                pass
        _PTY_PARSE_CACHE[key] = out
    return out

# ---------------------------------------------------------------------------
# JSON API routes (all read-only)
# ---------------------------------------------------------------------------
@pane_live_router.get("/api/pane/{addr}")
@_executors.admitted(_executors.admission("pane"), ("addr", "lines", "scrollback"))
async def api_pane(addr: str, lines: int = config.PANE_VIEW_LINES, scrollback: int = 0):
    """On-demand fresh capture of a pane: {addr, lines:[...]}.

    ``addr`` is a ptyd session id. Degrades to an empty list ("session not found").

    ``scrollback`` (>0) asks for the pane's HISTORY rather than just its visible screen, so
    the LARGE Live-terminal view has scroll content; 0 = visible screen only. The magnitude is
    not a row count: ``holo_terminal.capture`` reads it only as "is a history wanted", and
    returns the whole ANSI-stripped ring either way. ``lines`` is the row budget, and it tails
    the result.
    """
    try:
        n = int(lines)
    except (TypeError, ValueError):
        n = config.PANE_VIEW_LINES
    if n <= 0:
        n = config.PANE_VIEW_LINES
    if n > 2000:
        n = 2000
    try:
        sb = int(scrollback)
    except (TypeError, ValueError):
        sb = 0
    if sb < 0:
        sb = 0
    # NO UPPER CLAMP. There was a `if sb > 5000: sb = 5000` here, and it bounded nothing:
    # `holo_terminal.capture` reads `scrollback` only as `is not None` to select the strip render
    # and never looks at the value, so 5,000 and 5,000,000 fetch the same bytes. The row budget is
    # `lines=n`, clamped above at 2,000, and that one is real. `sb or None` stays: for an HTTP
    # parameter, 0 meaning "just the visible screen" is the useful reading.
    out: List[str] = []
    try:
        # blocking ptyd snapshot — off the event loop so one slow pane cannot freeze the server
        text = await asyncio.to_thread(holo_terminal.capture, addr, lines=n, scrollback=(sb or None))
        if text:
            out = text.splitlines()[-n:]
    except Exception as exc:
        log.warning("/api/pane/%s failed (%s)", addr, exc)
        out = []
    return JSONResponse({"addr": addr, "lines": out})


@pane_live_router.get("/api/session_log/{addr}")
@_executors.admitted(_executors.admission("session_log"), ("addr", "tail", "tools"))
async def api_session_log(addr: str, tail: int = 0, tools: int = 1):
    """History view feed: far MORE of a session than the width-locked live grid.

    ``addr`` is a pane_id ("%18") or address. We resolve the pane to the agent's OWN
    on-disk JSONL transcript (claude/codex) and return it reflowed full-width; if a
    non-agent pane has no transcript, we fall back to the RAM capture accumulator.
    Always read-only. Degrades to an empty list.

    Returns {addr, source: "claude"|"codex"|"capture"|"startup"|"none", path?, lines, total,
    turns?, suppressed_turns, suppression_reason}. ``path`` names the chat-history store file when
    (and only when) the conversation was
    served FROM the accumulated store — the provenance signal that keeps a regression to
    screen-scraping visible in the payload. ``turns`` — present ONLY when the stored .md was
    served — is the parallel
    "when said" stamp array [{i, role, ts}] indexing into ``lines`` (the UI's time chips);
    PTY-parse lanes omit it (no stored stamps → no chips).
    ``source == "startup"`` (empty lines) => an agent pane still on its welcome banner.
    An agent pane whose JSONL has not resolved falls back to the live screen capture
    (``source == "capture"``) rather than a blank placeholder, so the view is never empty.
    ``tail`` (>0) caps to the last N lines.
    """
    include_tools = str(tools) != "0"

    def _recorder_serve(rec_addr: str, kind=None):
        """§7d helper: serve the OBSERVATORY's own recording as the History fallback.

        Parsed with the pane's DEDICATED parser by ``kind`` (generic pty fallback for unknown), via
        ``_parse_recorded``. Returns (lines, source) or None. The parsed output keeps source="pty"
        ALWAYS (F-C): the UI's "pty · N lines" badge is the honest provenance signal that this is a
        screen-scrape, not the agent's real JSONL (R7). Raw fallback (parser found nothing) renders
        plain via "recorded-raw" (S8). Read-only.
        """
        try:
            raw = _recorder.tail_lines(rec_addr)
        except Exception:
            return None
        if not raw:
            return None
        parsed = _parse_recorded(raw, kind, include_tools)
        if parsed:
            return parsed, "pty"
        return raw, "recorded-raw"

    # True once _build serves the LIVE colour path (claude/opencode). It gates the on-view assistant
    # write-sync OFF for that path: colour is a DISPLAY re-derivation of the raw ring, and the ~8s
    # archive sweep — which parses the STRIPPED capture, the store's authoritative writer — is what
    # persists turns. Feeding colour-parsed lines to the sync could, if the colour and shape parses
    # ever diverged, hash-miss and double-file an assistant turn; skipping removes that entirely and
    # keeps this card strictly read-path (the sweep loses nothing — it is authoritative).
    _served_colour = {"v": False}
    # True once _build serves the conversation FROM the durable .md (`_convo_from_history` — the
    # store itself). The SAME gate discipline, second lane: re-ingesting lines the store just
    # SERVED can never teach it anything and can only corrupt — the served stream went through
    # `conversation_markers`, which strips blank lines, so served ≠ stored → hash-miss → the sync
    # re-appends the store's own turns as NEW sections (run 2026-07-24_0003, live-proven: one cold
    # view on an idle pane appended two sections at 16:21:59, byte-exact the turns the fetch had
    # served). Serving must NEVER write — the sweep is the authoritative writer. Keyed on
    # "served FROM the store", never on CLI kind: it protects every CLI, and a kind-keyed gate
    # would rotate the bug to the next CLI. The PTY-parse lanes keep their sync — they are the
    # lanes that can genuinely learn a turn.
    _served_store = {"v": False}

    def _built(lines, source, path=None, turns=None, suppression_stats=None):
        stats = suppression_stats or {}
        count = int(stats.get("count") or 0)
        reasons = stats.get("reasons") or {}
        reason = ",".join(f"{name}:{reasons[name]}" for name in sorted(reasons)) if count else ""
        return lines, source, path, turns, count, reason

    def _build():
        now = _now().timestamp()
        pid = holo_terminal.pane_pid(addr)
        cap = holo_terminal.capture(addr, scrollback=config.LIVE_PANE_SCROLLBACK)
        command = None
        try:
            for p in holo_terminal.list_panes():
                if p.get("pane_id") == addr or p.get("addr") == addr:
                    command = p.get("command")
                    break
        except Exception:
            command = None
        # Phase E: the Conversation view is SCREEN-driven for EVERY kind — parsed from the rendered
        # terminal, never from durable JSONL/SQLite (this app no longer reads any CLI's private
        # storage). If an AGENT pane is still on its startup/welcome banner with no conversation yet,
        # do NOT dump that boilerplate into the view — return a clean empty "startup" state the client
        # renders as a placeholder.
        _, agent_kind = transcript_mod.agent_process_for(addr, pid)
        command_kind = (command or "").lower()
        terminal_kinds = ("qwen", "antigravity", "grok", "kimi")
        agent_kinds = ("claude", "codex", "opencode", "wavefront", "hermes") + terminal_kinds
        is_agent_pane = agent_kind in agent_kinds or command_kind in agent_kinds or command_kind == "agy"
        # An agent pane still on its WELCOME/startup banner has no real conversation yet.
        # Return the live capture so the operator sees the terminal content (model/cwd/banner)
        # rather than a blank placeholder — still tagged "startup" so the client can style it
        # differently (no transcript bubble rendering).
        is_terminal_history_pane = (agent_kind in terminal_kinds
                                    or command_kind in terminal_kinds
                                    or command_kind == "agy")
        # antigravity + qwen + grok are included even though they're "terminal" runtimes: they SCROLL
        # their history and their PTY scrollback is repaint-mangled (the live-screen parse below
        # fragments a wrapped reply, and renders MORE/less text purely by terminal SIZE — a smaller pane
        # shows fewer rows). Their stored chat_history — built by the sweep from the CLEAN visible screen
        # + the obs send box — is the reliable, size-independent source, so serve it here (the scrollback
        # path stays as the fallback when nothing is stored yet).
        _is_history_kind = (agent_kind in ("claude", "codex", "opencode", "qwen", "antigravity", "grok", "kimi")
                            or command_kind in ("claude", "codex", "opencode", "qwen", "antigravity", "agy", "grok", "kimi"))
        # History kinds (claude/codex/opencode): the Conversation is the CLEAN, screen-driven
        # chat_history we already stored. Serve it BEFORE the startup gate — a fresh pane whose
        # welcome banner still trips is_startup_screen (codex's box carries "/model to change" +
        # "YOLO mode") would otherwise RAW-DUMP that banner+chrome even though clean turns exist.
        # SINGLE-SOURCE view widening (2026-07-24): the same clean .md is served for ANY AGENT
        # pane whose chat is SEND-BOX-DRIVEN (hermes/wavefront included) — under single-source
        # user turns the .md already IS the finished strip+overlay, so the PTY live-parse lane
        # below keeps ONLY panes that are neither durable-history NOR send-box-driven (a pure
        # pane-driven pane, whose PTY user rows are the ONLY user context that exists — the
        # single-source .md deliberately has none; there the view and the .md intentionally
        # disagree). Scoped to AGENT panes: a shell pane can also carry a send-box chat (the box
        # works for any pane) but is never swept, so its .md holds bare user turns with no
        # replies — NOT a conversation; the shell keeps its live-screen "capture" lane. The flag
        # is computed for every agent kind on the prose tab (cheap: registry lookup + cached
        # frontmatter flag): a send-box-driven KIMI pane needs it too — kimi's stored convo is
        # otherwise only DEFERRED below and the PTY live-parse (which still carries PTY user
        # rows) would win over the clean .md.
        _sendbox = _sendbox_driven_chat(addr) if (is_agent_pane and not include_tools) else False
        # A PROVIDER-BOUND pane's Conversation is written from the CLI's own session store,
        # whatever the kind — so it is served from that store too. Keyed on the registry, not
        # on a kind list: hermes was missing from `_is_history_kind`, and a train pane's chat
        # (briefing + three streamed replies durably stored) was still served from the PTY
        # parse (live 2026-10-02, train run 2026-10-02_0022).
        _provider_bound = (is_agent_pane and not include_tools and
                           _provider_source_info(addr).get("effective_source") == "provider")
        if not include_tools and (_is_history_kind or _sendbox or _provider_bound):
            _, _convo_kind = _screen_parser_for(agent_kind, command_kind)
            # STORE-FIRST (train 2026-07-31_0005): a pane with a chat-history file serves the
            # ACCUMULATED store — the full, timestamped conversation — never a live-screen
            # re-derivation. The old order (colour re-render of the raw ring for claude/opencode,
            # the live PTY parse winning for kimi) re-parsed the SCREEN on every poll: it flapped
            # (a repaint-heavy runtime's derivation swung 4 -> 185 lines between polls), hid every
            # scrolled-off turn, and burned CPU (the pyte colour render alone was ~60% of a core
            # while a run was watched). The store is append-only and change-gated on
            # (mtime, size), so a settled pane's poll is one stat() — and scrolling back shows the
            # WHOLE session. The two sources are NEVER merged: the store wins outright whenever it
            # holds a settled turn; the screen (colour lane for claude/opencode — never for a
            # send-box chat, whose durable .md is the single-source transcript; the dedicated PTY
            # parse below for the rest) serves only a pane with NOTHING stored yet — a fresh spawn
            # still on its banner, or the first turn still in flight — and the payload says which
            # lane served (store => ``path`` + ``turns`` set; screen => neither).
            convo = _convo_from_history(addr)   # the patchable lines seam (unchanged)
            # (lines, stamps) from the SAME shared cache — in production md_src[0] IS the
            # convo stream above, so the stamps re-align to it exactly after the cleans.
            marker_suppression: dict = {}
            md_src = _convo_from_history_with_turns(
                addr, suppression_stats=marker_suppression)
            # A store containing ONLY a status-chrome turn legitimately yields no marker lines,
            # but it is still the served source because the payload must disclose that whole-turn
            # removal. Treat marker suppression itself as durable-store evidence.
            from_store = bool(convo) or bool(marker_suppression.get("count"))
            if not from_store:
                md_src = None                       # colour is a PTY re-derivation — no stored stamps
                convo = None if _sendbox else _live_colour_convo(addr, _convo_kind)
                if convo:
                    _served_colour["v"] = True      # gate the write-sync off (see _served_colour)
            if convo:
                # Seed the serve-stage accounting before any kind-specific cleaners run. Marker
                # cleanup may already have removed a stored turn, and Grok/Antigravity can remove
                # a later chrome-only turn here; every whole-turn removal contributes to this ONE
                # operator-visible total before generic compaction adds its own reasons below.
                suppression_stats: dict = marker_suppression if from_store else {}
                # grok REPAINTS its screen as it works (elapsed-time/“Turn completed” overlays, gutter
                # digits), so the sweep stored several near-identical variants of one reply as separate
                # turns — they show as the SAME answer repeated. Collapse them with the same turn
                # compaction the hermes merge uses (identical + startswith/endswith-compatible assistant
                # turns merge; prompt-echo turns drop). Scoped to grok — the other history kinds have
                # stable screens and store one clean turn each, so this is a no-op for them.
                if _convo_kind == "grok":
                    convo = _grok_clean_convo(convo, suppression_stats=suppression_stats)
                elif _convo_kind == "antigravity":
                    convo = _antigravity_clean_convo(
                        convo, suppression_stats=suppression_stats)
                # Collapse re-wrapped / duplicate turns for EVERY history kind: codex/claude/opencode/
                # antigravity/qwen can also store the same reply more than once when the rendered screen
                # re-wrapped between sweeps (the "GPT repeats the reply N times" bug). The parallel store
                # metadata is load-bearing: distinct provider ids are distinct replies whatever their
                # text, while identity-less screen renders compact only inside one prompt owner.
                precompact_turns = (_align_turns_to_lines(convo, md_src[0], md_src[1], _convo_kind)
                                    if md_src is not None else None)
                compact_meta = (_turn_meta_for_lines(convo, precompact_turns)
                                if precompact_turns is not None else None)
                convo = _flatten_turns(_compact_turns(
                    _transcript_turns(convo), turn_meta=compact_meta,
                    suppression_stats=suppression_stats))
                # The "when said" stamps ride alongside the .md lane ONLY (the colour lane is a PTY
                # re-derivation with no stored stamps). The cleans/compact above can drop/merge a
                # turn, so the stored stamps are re-aligned to the FINAL stream by (role, body).
                turns = (_align_turns_to_lines(convo, md_src[0], md_src[1], _convo_kind)
                         if md_src is not None else None)
                if turns is not None:
                    # The file keeps append order as durable evidence; the Conversation is a turn
                    # view. Place each settled provider reply under the ledger prompt the
                    # coordinator aligned it to (durable in the identity sidecar) — a reply-less
                    # prompt renders alone and shifts nothing — then carry the re-indexed stamps
                    # into the existing tail/delivery stages. Anything less than a fully
                    # identified provider stream is served in durable order, byte-identical.
                    convo, turns = _order_provider_conversation(
                        convo, turns, _provider_alignment_for(addr))
                if from_store:
                    _served_store["v"] = True     # serving the store's own .md — never write back
                return _built(convo, _convo_kind,
                              (_chat_file_path(addr) if from_store else None), turns,
                              suppression_stats)
            if from_store:
                # Marker cleanup can remove the store's ONLY turn before the kind cleaners above
                # have any lines to process. Serve the honest empty result with its count/reason
                # instead of falling through to a screen lane and losing the disclosure.
                _served_store["v"] = True
                return _built([], _convo_kind, _chat_file_path(addr), [], marker_suppression)
        # These full-screen runtimes own completion-gated parsers; always let those decide
        # whether the visible screen contains a real conversation.
        if is_agent_pane and not is_terminal_history_pane and transcript_mod.is_startup_screen(cap):
            if _is_history_kind:
                # A history kind on its welcome banner with NO stored turns yet → a CLEAN empty
                # placeholder, never the raw banner (the dedicated parser / stored chat takes over the
                # moment a real turn appears). This is why "just said hi" no longer renders raw chrome.
                return _built([], "pending")
            screen = holo_terminal.capture(addr)
            lines = screen.splitlines() if screen and screen.strip() else (cap or "").splitlines()
            return _built(lines, "startup")
        # Agent pane, JSONL not yet resolved (TTL window after startup, or fingerprint miss).
        # Try PTY transcript parse first — if the visible screen has conversation markers we get a
        # proper transcript even without a JSONL ref. This closes the ~30s gap where the client
        # would otherwise fall back to raw "capture" while the session cache TTL is still hot.
        # If the PTY parser finds nothing either, return "pending" (empty) so the client doesn't
        # flash raw terminal chrome in conversation view — the JSONL ref will resolve shortly.
        screen = holo_terminal.capture(addr)
        cap_lines = (screen or cap or "").splitlines()
        if is_agent_pane:
            # Conversation (prose) view: source the FULL accumulated, screen-driven chat_history for
            # this pane (both sides, up to SESSION_LOG_MAX_LINES) — NOT just the on-screen tail, so
            # earlier turns that scrolled off the TUI still show. Change-gated on the chat file's
            # (mtime,size) inside _convo_from_history, so an unchanged chat costs one stat(), not a
            # re-parse → fast, no lag when flipping panes. The "All" tab (include_tools) keeps the live
            # screen parse below, which carries the tool blocks the prose history omits.
            # Scoped to the durable-history kinds (claude/codex/opencode/qwen/antigravity/grok/
            # kimi) PLUS any send-box-driven pane (the 2026-07-24 single-source widening above) —
            # the ones whose earlier turns scroll off the TUI or whose .md is already the clean
            # single-source transcript. The remaining terminal-only runtimes (a pane-driven
            # hermes/wavefront) keep their live-screen + merge path below, which is tuned to
            # their repaint/scroll behaviour — and for those the PTY user rows are the ONLY user
            # context that exists (the single-source .md deliberately has none), so the view
            # showing them is honest replay, not echo.
            # (History-kind _convo_from_history is served ABOVE, before the startup gate. What's left
            # here is the live-screen parse: the "All" tab, and a history-kind that is mid-first-turn
            # with nothing stored yet — its dedicated parser strips the chrome so it never raw-dumps.)
            # Hermes has no JSONL transcript. Parse the VISIBLE screen (cap_lines is screen-first):
            # it's a single clean pyte render of the current exchange. We deliberately do NOT use
            # the scrollback (`cap`) here — a full-screen TUI REPRINTS paragraphs as it redraws, so
            # the scrollback is repaint-polluted (duplicated + fragmented turns, observed live). The
            # recorder has the same problem. Tag the source "hermes" so the UI labels it correctly.
            no_jsonl_runtime = (agent_kind in ("hermes", "grok", "qwen", "antigravity", "kimi")
                                  or command_kind in ("hermes", "grok", "qwen", "antigravity", "agy", "kimi"))
            is_grok = agent_kind == "grok" or command_kind == "grok"
            is_kimi = agent_kind == "kimi" or command_kind == "kimi"
            is_qwen = agent_kind == "qwen" or command_kind == "qwen"
            is_antigravity = (agent_kind == "antigravity"
                              or command_kind in ("antigravity", "agy"))
            # Antigravity and Qwen scroll their history (unlike Hermes which repaints). The user's
            # submitted message is often scrolled off the visible screen when the AI's reply is long.
            # Use the PTY scrollback so the parser can find the `> user_message` that precedes the
            # response. Scrollback is already in `cap` (fetched above with LIVE_PANE_SCROLLBACK).
            # BUT bound it: a long-lived qwen TUI can accumulate a ~1 MB / tens-of-thousands-of-lines
            # ring, and the response is tailed to `tail` (4000) lines anyway — parsing the entire ring
            # every poll is wasted CPU (worse under multi-tab GIL contention). Keep the last 8000 lines:
            # far more than the 4000-line output cap needs, so nothing visible is lost.
            if is_kimi:
                # Kimi's repaint stream can leave tens of thousands of blank/spinner lines after
                # a long answer. Tailing before parsing can drop the actual reply; the Kimi parser
                # de-noises aggressively, so feed it the full strip buffer.
                cap_lines = (cap or screen or "").splitlines()
            elif is_antigravity or is_qwen:
                cap_lines = (cap or screen or "").splitlines()[-8000:]
            is_claude = agent_kind == "claude" or command_kind == "claude"
            is_codex = agent_kind == "codex" or command_kind == "codex"
            is_opencode = agent_kind == "opencode" or command_kind == "opencode"
            is_wavefront = agent_kind == "wavefront" or command_kind in ("wavefront", "local")
            is_hermes = agent_kind == "hermes" or command_kind == "hermes"
            # Per-kind terminal parser: EVERY runtime routes to its OWN dedicated module (isolated so a
            # per-runtime fix can't blow up the others). The final `else` is unreachable — to be in this
            # branch the pane is an agent whose kind is one of the eight above — so it falls to a no-op.
            _parser = (antigravity_transcript_mod.parse if is_antigravity
                       else qwen_transcript_mod.parse if is_qwen
                       else grok_transcript_mod.parse if is_grok
                       else kimi_transcript_mod.parse if is_kimi
                       else claude_transcript_mod.parse if is_claude
                       else codex_transcript_mod.parse if is_codex
                       else opencode_screen_mod.parse if is_opencode
                       else wavefront_transcript_mod.parse if is_wavefront
                       else hermes_transcript_mod.parse if is_hermes
                       else _no_conversation)
            _pkind = ("antigravity" if is_antigravity else "qwen" if is_qwen else "grok" if is_grok
                      else "kimi" if is_kimi
                      else "claude" if is_claude else "codex" if is_codex
                      else "opencode" if is_opencode else "wavefront" if is_wavefront
                      else "hermes" if is_hermes else "none")
            pty_lines = _cached_pty_parse(_pkind, _parser, cap_lines, include_tools)
            if pty_lines:
                if no_jsonl_runtime and not is_grok and not is_qwen and not is_antigravity and not is_kimi:
                    pty_lines = _remember_hermes_transcript(addr, pid, include_tools, pty_lines, now)
                # Phase E: screen is the canonical source now, so claude/codex/opencode tag by their
                # own kind (not "pty") — the durable-JSONL provenance distinction no longer exists.
                # kimi is in no_jsonl_runtime but is its OWN history-kind (like grok), so it tags "kimi"
                # BEFORE the hermes fallback — else it would mislabel as hermes (the wavefront P2 trap).
                source = ("antigravity" if is_antigravity else "qwen" if is_qwen
                          else "grok" if is_grok else "kimi" if is_kimi
                          else "hermes" if no_jsonl_runtime
                          else "claude" if is_claude else "codex" if is_codex
                          else "opencode" if is_opencode else "wavefront" if is_wavefront
                          else "pty")
                return _built(pty_lines, source)
            if is_qwen or is_antigravity:
                # Fresh or currently streaming: the terminal parser refuses an incomplete final
                # assistant turn, so keep the Conversation pane clean until completion.
                return _built([], "pending")
            if is_grok or is_kimi:
                # Empty parse (a fresh grok/kimi pane on its input box, no turns yet) → clean placeholder
                # (never the hermes recorder fallback below — they are their own history-kinds).
                # The store already had its chance ABOVE (store-first): reaching here means nothing
                # is stored either, so "pending" is the honest state.
                return _built([], "pending")
            if no_jsonl_runtime:
                # Hermes has no durable JSONL, and the recorder/scrollback stream is repaint-
                # polluted by the full-screen TUI (duplicated prompt chrome, counters, diffs,
                # status fragments). If the current visible screen has redrawn to a bare prompt,
                # keep the last clean model transcript from this process instead of replaying
                # noisy historical captures or blanking the panel.
                cached = _cached_hermes_transcript(addr, pid, include_tools, now)
                if cached:
                    return _built(cached, "hermes")
                try:
                    salvaged = _hermes_recorder_salvage(_recorder.tail_lines(addr))
                except Exception:
                    salvaged = []
                if salvaged:
                    salvaged = _remember_hermes_transcript(addr, pid, include_tools, salvaged, now)
                    return _built(salvaged, "hermes")
                return _built([], "pending")
            # §7d.2: serve the observatory's recording before the empty "pending" placeholder
            # (covers a dead-but-still-listed agent pane whose JSONL never resolved — S6). Only
            # reached when the dedicated parser ALSO found nothing (a blank/dead pane); a live history
            # kind with real content already returned its clean parse/stored chat above.
            rec = _recorder_serve(addr, agent_kind or command_kind)
            # A history kind (claude/codex/opencode/qwen/antigravity) must NEVER show the RAW recorder
            # fallback — that is mangled scrollback (the repeated welcome box + `78[>0q`/`(B(B` ANSI
            # artifacts a user saw in a claude pane after a restart). Its clean sources are the stored
            # chat + dedicated parser (handled above); when those are empty it gets a clean "pending"
            # placeholder. The PARSED recorder ("pty") is still served (a real scrape, honestly badged).
            if rec is not None and not (_is_history_kind and rec[1] == "recorded-raw"):
                return _built(rec[0], rec[1])
            return _built([], "pending")
        # §7d.3: a non-agent / dead pane whose live RAM capture is empty — if the recorder has
        # a recording (e.g. a dead shell that scrolled output before it died), serve it instead
        # of a blank "capture". A live shell with screen content keeps today's path unchanged.
        if screen and screen.strip():
            return _built(screen.splitlines(), "capture")
        ram_tail = _session_store.tail(addr)
        if not ram_tail:
            rec = _recorder_serve(addr, agent_kind or command_kind)
            if rec is not None:
                return _built(rec[0], rec[1])
        return _built(ram_tail, "capture")

    # PERF GATE (docs/archive/OBS_PERF_GATE_PLAN.md P0): /api/session_log has NO time component, so if ptyd's
    # cheap change-signal (last_activity, ring_bytes) is unchanged for this pane, the captured screen +
    # parsed transcript are identical — serve the cached (lines, source, path) and skip capture()+parse
    # entirely. last_activity moves on every PTY write, so a hit can never serve stale output.
    from observatory import pane_cache as _pc

    def _cache_key_inputs():
        # OFF THE EVENT LOOP (capacity card 2026-11-20_0001): every read below is blocking I/O — a
        # ptyd session-list call, chat-registry and sidecar stats/reads, a provider registry
        # lookup — and used to run inline on the loop for every Conversation poll. Same calls, same
        # order, now one awaited worker step.
        sig = _pc.pane_sig(addr)
        # pane_sig alone is NOT a complete change-signal: a history-kind's Conversation is served
        # from the STORED chat file, which the background archive sweep appends to with no PTY
        # write — so fold the stored chat's (chat_id, mtime, size) into the key, else an idle pane
        # serves a stale pre-sweep build until the next repaint/remount (the antigravity reply-lag
        # bug). See _session_log_chat_sig.
        chat_sig = _session_log_chat_sig(addr)
        delivery_rows = []
        delivery_sig = None
        if chat_sig:
            try:
                from chat_history import delivery_status as _delivery
                delivery_rows = _delivery.rows_for_chat(chat_sig[0])
                delivery_sig = _delivery.stat_for_chat(chat_sig[0])
            except Exception:
                delivery_rows, delivery_sig = [], None
        # Provider transcript source (read-only registry lookup): the payload always says which
        # source this pane's Conversation was ASKED to use and which it actually uses — a fallback
        # or health stop must be visible, never silent. Folded into the cache key because these
        # fields can change with NO pane/store change (the coordinator marking a fallback), and a
        # cached body must never pin the old answer.
        return sig, chat_sig, delivery_rows, delivery_sig, _provider_source_info(addr)

    _sig, _chat_sig, _delivery_rows, _delivery_sig, _src_info = \
        await asyncio.to_thread(_cache_key_inputs)
    _src_sig = (_src_info["effective_source"], _src_info["fallback_reason"],
                _src_info.get("binding_pending_reason", ""),
                _src_info.get("hold_reason", ""),
                bool(_src_info.get("provider_health")))
    _key = (addr, _sig, _chat_sig, _delivery_sig, include_tools, _src_sig)
    _cached = _pc.SESSIONLOG.get(_key) if _sig else None
    if _cached is not None:
        lines, source, path, turns, suppressed_turns, suppression_reason = _cached
    else:
        try:
            lines, source, path, turns, suppressed_turns, suppression_reason = \
                await asyncio.to_thread(_build)
        except Exception as exc:
            log.warning("/api/session_log/%s failed (%s)", addr, exc)
            lines, source, path, turns, suppressed_turns, suppression_reason = \
                [], "none", None, None, 0, ""
        if _sig:
            _pc.SESSIONLOG.put(
                _key, (lines, source, path, turns, suppressed_turns, suppression_reason))
    # Chat-history Phase 2 (chat_history/ owns the write): capture assistant REPLIES from the
    # STABLE parsed transcript (durable JSONL sources only by default — screen-scrape sources
    # are repaint-polluted and excluded). Runs on the full pre-tail lines, hash+fragment
    # deduped so repeated polls append nothing new. Best-effort; can never affect the response.
    def _chat_assistant_sync():
        try:
            from chat_history import store as chat_history   # sibling write surface (outside observatory/)
            if not chat_history.is_trusted_source(source):
                return
            chat_history.sync_assistant_messages(
                chat_history.resolve_pane(addr), lines, source=source)
        except Exception as exc:  # never let chat-history logging break anything
            log.warning("/api/session_log/%s chat-history assistant sync skipped (%s)", addr, exc)
        finally:
            with _chat_write_guard:
                _chat_write_inflight.discard(addr)
    # Fire-and-forget on the dedicated single chat-write thread — NEVER block the response or the
    # shared request pool. Skip if a write for this pane is already queued (bounds the backlog); the
    # archive sweep captures anything an on-view skip misses.
    from chat_history import store as _ch
    # skip on a cache hit (no new output), when the LIVE colour path was served (display-only —
    # the archive sweep is the authoritative writer; see _served_colour), OR when the served
    # conversation came FROM the durable .md itself (re-ingesting the store's own served lines
    # corrupts it — served ≠ stored after the blank-line strip; see _served_store). The
    # PTY-parse lanes below keep their sync: those can genuinely learn a turn.
    # PROVIDER-BOUND PANES NEVER TAKE THE ON-VIEW WRITE: their Conversation is owned by the
    # coordinator's identity-keyed path, and this door's content-dedup ingest is exactly the
    # screen-derived writer the card demotes to a control for them (the sweep's control check
    # covers the divergence job; this on-view lane just serves).
    if _cached is None and not _served_colour["v"] and not _served_store["v"] \
            and _src_info["effective_source"] != "provider" \
            and _ch.is_trusted_source(source):
        with _chat_write_guard:
            already = addr in _chat_write_inflight
            if not already:
                _chat_write_inflight.add(addr)
        if not already:
            try:
                _CHAT_WRITE_POOL.submit(_chat_assistant_sync)
            except Exception:
                with _chat_write_guard:
                    _chat_write_inflight.discard(addr)
    try:
        t = int(tail)
    except (TypeError, ValueError):
        t = 0
    # Serialised-body cache (train 2026-07-31_0005 rework): on a SESSIONLOG hit the served tuple is
    # identical for the identical key, so the response body for (key, tail) is deterministic — yet
    # the page's 1.6s poll re-serialised it every time, and for a multi-MB store the 4000-line tail
    # is ~0.5 MB of JSON: that serialisation alone was the idle-CPU residual vs baseline (the base
    # lane's screen fragment is ~30 lines). Reuse the serialised body; the key covers everything
    # the body depends on (a changed pane/store changes _sig/_chat_sig, so a hit can never serve
    # stale content). Only armed when _sig is truthy — the same condition that makes SESSIONLOG
    # itself safe. Bounded: a busy pane churns keys per repaint, so clear wholesale past a few
    # entries rather than heap up big bodies.
    if _sig:
        _body = _RESP_BODY_CACHE.get((_key, t))
        if _body is not None:
            return Response(content=_body, media_type="application/json")
    if t > 0:
        full = len(lines)
        lines = lines[-t:]
        if turns:
            # The tail cut drops lines from the FRONT — re-index the stamps into the tailed
            # stream the same way conversation_markers_with_turns applies its own cap.
            cut = full - len(lines)
            if cut > 0:
                turns = [{**e, "i": e["i"] - cut} for e in turns if e["i"] >= cut]
    if turns is not None and _delivery_rows:
        try:
            from chat_history import delivery_status as _delivery
            turns = _delivery.annotate_turns(turns, _delivery_rows)
        except Exception:
            turns = [dict(turn) for turn in turns]
    # ``turns`` (the parallel "when said" stamps) rides the .md lane ONLY — PTY-parse lanes
    # (pane-driven, or the live colour re-derivation) have no stored stamps, so the key is
    # omitted entirely there and the UI renders no time chips.
    resp = {"addr": addr, "source": source, "path": path,
            "lines": lines, "total": len(lines), **_src_info,
            "suppressed_turns": suppressed_turns,
            "suppression_reason": suppression_reason,
            "delivery_status": [row for row in _delivery_rows
                                if row.get("state") != "accepted"]}
    if turns is not None:
        resp["turns"] = turns
    out = JSONResponse(resp)
    if _sig:
        if len(_RESP_BODY_CACHE) >= _RESP_BODY_CACHE_MAX:
            _RESP_BODY_CACHE.clear()
        _RESP_BODY_CACHE[(_key, t)] = out.body
    return out

# Markers emitted by transcript._format(): a record block starts with one of these.
_USER_MARK = "❯ user"        # "❯ user"
_ASST_MARK = "● assistant"   # "● assistant"


def _no_conversation(lines, include_tools=True):
    """The only 'fallback parser' left: an unknown/unresolved kind has NO conversation grammar, so
    return nothing and let the caller show the raw terminal. Replaces the old generic pty_transcript —
    every AI now has its own dedicated parser, so there is nothing generic left to parse."""
    return []


def _latest_reply_from_lines(lines: List[str]) -> tuple:
    """From ``read_tail()`` display lines (blocks led by ``❯ user`` / ``● assistant``),
    return ``(role, text)`` for the COMPLETE latest reply = ALL assistant text after the
    LAST user marker, concatenated across tool-interrupted fragments. ``("none", "")`` when
    there is no assistant text yet (the agent has not replied to the latest message).

    Doing this server-side is the doc-2 win: the client no longer has to stitch together a
    streamed/tool-interrupted reply from raw lines (the brittle part). Pure + read-only.
    """
    last_user = -1
    for i, ln in enumerate(lines):
        if ln == _USER_MARK:
            last_user = i
    out: List[str] = []
    cur = None
    for ln in lines[last_user + 1:]:
        if ln == _ASST_MARK:
            cur = "assistant"; continue
        if ln == _USER_MARK:
            cur = "user"; continue
        if cur == "assistant" and ln:
            out.append(ln)
    text = "\n".join(out).strip()
    return ("assistant", text) if text else ("none", "")

def _claude_turn(addr: str):
    """claude's own record of its latest turn for a provider pane (``{absorbed, ended}``), or
    None when it cannot be read — see ``provider_reply.claude_latest_turn``."""
    from chat_history import provider_reply
    from chat_history.adapters._shared import _untilde
    rec = provider_reply._registry_record(addr) or {}
    path = _untilde(str(rec.get("transcript_path") or ""))
    return provider_reply.claude_latest_turn(path) if path else None


def _folded_reply(lines: List[str], absorbed) -> str:
    """The reply that also answers the trailing user turns claude ABSORBED into it, or "".

    claude folds a message sent mid-turn into the running turn (``absorbed_mid_turn``); the
    store files the one reply under the turn's first prompt, so those messages trail it with
    nothing after them and ``_latest_reply_from_lines`` reads "no reply" forever (2026-10-25:
    every long voice turn went unspoken). Only when EVERY trailing user turn is one claude
    absorbed into its latest turn is the reply before them theirs. Pure."""
    from chat_history import provider_reply
    first_trailing = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == _ASST_MARK:
            break
        if lines[i] == _USER_MARK:
            first_trailing = i
    else:
        return ""                       # no reply anywhere before them
    if first_trailing is None:
        return ""
    users, cur = [], None
    for ln in lines[first_trailing:]:
        if ln == _USER_MARK:
            cur = []
            users.append(cur)
        elif cur is not None:
            cur.append(ln)
    if not absorbed or not all(
            provider_reply.fold_text("\n".join(u)) in absorbed for u in users):
        return ""
    return _latest_reply_from_lines(lines[:first_trailing])[1]


def _latest_user_turn_id(lines: List[str], turns: List[dict]) -> str:
    """TALK-06: an identity for the user turn the latest reply answers, from the STORED chat (the
    same source on every poll). The reply hash stays text-only; /talk also compares this, so a
    reply identical in text to the previous one ('ok' after 'ok') is still a new reply to speak.
    The newest user turn's heading stamp + ingress seq — NOT a count of user lines, which goes flat
    once the chat passes the SESSION_LOG_MAX_LINES window. Falls back to the count without stamps."""
    for t in reversed(turns or []):
        if isinstance(t, dict) and t.get("role") == "user" and (t.get("ts") or t.get("input_seq") is not None):
            return f"{t.get('ts') or ''}#{t.get('input_seq') if t.get('input_seq') is not None else ''}"
    return "n%d" % sum(1 for ln in lines if ln == _USER_MARK)


def _latest_user_input_seq(turns: List[dict]):
    """The ingress ``input_seq`` of the newest stored user turn, or None when it carries none.

    The same seq ptyd's committed ledger event gave the /send response (``input_events[].seq``),
    so /talk can tell the reply to ITS message from the reply to an earlier one by identity."""
    for t in reversed(turns or []):
        if isinstance(t, dict) and t.get("role") == "user":
            seq = t.get("input_seq")
            return seq if isinstance(seq, int) and not isinstance(seq, bool) else None
    return None


@pane_live_router.get("/api/session_log/{addr}/latest_reply")
@_executors.admitted(_executors.admission("latest_reply"), ("addr",), last_good=False)
async def api_session_log_latest_reply(addr: str):
    """P1c (HoloChat full talk loop): the COMPLETE latest assistant reply for a pane, for TTS.

    Read-only. The reply text comes from the pane's **stored clean chat** (the role-tagged,
    deduped turns the archive sweep writes — the same source ``/api/chat_history`` serves),
    NOT a re-parse of the raw PTY screen: ``_convo_from_history`` yields the ``❯ user`` /
    ``● assistant`` marker stream and ``_latest_reply_from_lines`` stitches ALL assistant text
    after the LAST user marker = the complete latest reply TURN. Its hash is therefore a stable
    turn identity (survives screen repaints), so the page dedupes speech per turn, not per paint.

    A codex pane the provider coordinator has BOUND is the exception, and the first choice: its
    reply is read from the rollout's own records (``chat_history.provider_reply``) — the turn's
    ``final_answer`` message, never a commentary note, the stored chat's stitch, or the screen.

    Returns ``{addr, role, text, hash, complete, source, covered, turn, reply_source}`` plus, when
    known, the identity fields below:
      * ``hash``     — short stable sha1 of ``text`` (per-turn TTS dedupe / stability detection);
      * ``complete`` — provider records: a final answer exists or the turn ended. Otherwise True
        when the pane is NOT actively working (no ``esc to interrupt`` in the live tail), a cheap
        working-state gate — the reply TEXT is never sourced from that capture;
      * ``final``    — provider records only: ``text`` IS the turn's final answer (structural, so
        the page needs no second stable read before speaking it);
      * ``turn``     — the user turn the reply answers (``codex:<prompt message id>`` or the
        stored ``<stamp>#<input_seq>``); ``input_seq`` (stored chat) / ``prompt`` + ``prompt_at``
        (provider records) let the page match it to the message IT sent;
      * ``attribution`` / ``unattributed`` — wavefront only: ``operator`` when the goal is
        verifiably a clean human ledger event (``input_seq``), else ``machine`` or ``unknown``
        and ``unattributed`` true — never the reply to a message the page sent (held, not
        compared by text; a consumer requires ``operator`` for a ``wavefront:`` turn);
      * ``progress`` — provider records only: the latest commentary note while no final exists
        (display only — never spoken, never a reply);
      * ``reply_source`` — ``provider_record`` | ``stored_chat`` | ``screen``;
      * ``covered``  — True when the pane's CLI actually produces a stored chat we can read: it has
        a dedicated screen parser AND its kind is in the archive set (the same parsers feed the sweep
        that writes the stored chat). False for a shell / an unsupported CLI / a kind excluded from
        archiving, so the page shows a "no transcript for this agent" note and never speaks or dumps
        raw screen (graceful degradation) instead of a permanent "working…".
    Degrades to an empty reply (``role:"none"``, ``covered:false``) on any error; never raises.
    """
    def _build():
        # Resolve the pane kind ONLY to know whether this CLI has stored-chat parser coverage
        # (the `covered` flag). The reply text is sourced from the stored chat below, never here.
        pid = holo_terminal.pane_pid(addr)
        _, agent_kind = transcript_mod.agent_process_for(addr, pid)
        command = None
        try:
            for p in holo_terminal.list_panes():
                if p.get("pane_id") == addr or p.get("addr") == addr:
                    command = p.get("command")
                    break
        except Exception:
            command = None
        parser, source = _screen_parser_for(agent_kind, command)
        # `covered` = this pane's CLI actually produces a stored chat /talk can read: it needs a
        # dedicated screen parser AND its kind must be in the archive set (the SAME parsers feed the
        # background sweep that writes the stored chat). Keying on both keeps the flag honest even if
        # an operator narrows CHAT_HISTORY_ARCHIVE_KINDS — a de-archived kind then shows the "no
        # transcript" note instead of a permanent "working…". By default every parser kind is archived
        # (claude/codex/opencode/qwen/antigravity/grok/kimi/wavefront/hermes), so this is a no-op there.
        archive_kinds = getattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude", "codex"))
        if parser is None or source not in archive_kinds:
            # a shell, an unparsed CLI, or a kind excluded from stored-chat archiving → nothing to voice.
            return {"source": source if parser is not None else "none", "covered": False}
        # A wavefront pane bound to its OWN transcript answers from it: the turn after its latest
        # user event, complete when wavefront wrote the close (finish / error). The stored chat is a
        # screen parse that filed a "bash refused" row as a second assistant block (2026-10-25: a
        # short "hi" was spoken twice), and wavefront prints nothing while it works, so the screen
        # cannot say "still working" either. input_seq is the ledger event the goal came from.
        if source == "wavefront":
            from observatory import wavefront_session
            try:
                wf = wavefront_session.reply(addr)
            except Exception as exc:  # a reader defect degrades to the stored-chat path
                log.warning("/api/session_log/%s/latest_reply wavefront read failed (%s)",
                            addr, exc)
                wf = None
            if wf is not None:
                return {**wf, "source": source, "covered": True,
                        "reply_source": "provider_record"}
        # PROVIDER RECORDS FIRST (talk-voice-live-pipeline-repair, 2026-10-20). A codex pane the
        # coordinator has bound answers from its rollout: the `final_answer` message of the turn
        # after the last real prompt, complete the moment codex writes it. No terminal busy guess,
        # no wait for the coordinator to publish, no commentary note, no screen text — see
        # chat_history/provider_reply.py for the three wrong utterances this replaced.
        try:
            from chat_history import provider_reply
            prov = provider_reply.pane_reply(addr, pid)
        except Exception as exc:  # a reader defect degrades to the stored-chat path, never a 500
            log.warning("/api/session_log/%s/latest_reply provider read failed (%s)", addr, exc)
            prov = {"mode": "pending"}
        if prov["mode"] == "codex":
            r = prov.get("reply")
            if r is None:          # bound, but the rollout holds no real prompt yet
                return {"source": source, "covered": True, "complete": False,
                        "reply_source": "provider_record"}
            return {"role": "assistant" if r["text"] else "none", "text": r["text"],
                    "source": source, "covered": True,
                    # a final_answer, or the turn ended (task_complete / turn_aborted)
                    "complete": bool(r["text"]) or r["ended"],
                    "final": bool(r["text"]), "phase": r["phase"],
                    "turn": "codex:" + r["prompt_id"], "prompt": r["prompt"],
                    "prompt_at": r["prompt_at"], "reply_id": r["reply_id"],
                    "reply_at": r["reply_at"], "progress": r["progress"],
                    "reply_source": "provider_record", "bound_via": prov.get("bound_via")}
        # Stored clean chat → marker lines (change-gated + cached, read-only, never mints). Empty []
        # when the pane has no chat / no reply yet → role "none" (the head keeps mirroring the agent's
        # visual_state while it works). This is the P1c "stored chat only" reply source.
        lines = _convo_from_history(addr)
        role, text = _latest_reply_from_lines(lines)
        # the per-turn stamps come from the SAME change-gated cache (no second parse)
        stamps = _convo_from_history_with_turns(addr)[1]
        turn = _latest_user_turn_id(lines, stamps)
        visible = holo_terminal.capture(addr, lines=config.PANE_VIEW_LINES) or ""
        complete = not holo_terminal._processing_re_for(addr).search(visible)   # the pane's OWN busy pattern
        reply_source = "stored_chat"
        claude_turn = (_claude_turn(addr) if prov["mode"] == "pending"
                       and prov.get("cli") == "claude" else None)
        if claude_turn is not None:
            # claude's own close record decides, not the footer's `esc to interrupt` (dropped
            # while a background task runs: a progress note was spoken as the reply, then the
            # whole reply again). An interrupted turn writes no close and is not auto-spoken.
            complete = claude_turn["ended"]
            # A turn a <task-notification> opened is not the turn whose reply precedes the
            # absorbed message in the stored chat: that reply answers the turn BEFORE it (live,
            # 2026-10-25: "started" was spoken again as the answer to the absorbed message, then
            # the real reply). Its own reply arrives filed under the absorbed message.
            if role == "none" and complete and not claude_turn.get("wrapper"):
                text = _folded_reply(lines, claude_turn["absorbed"])
                role = "assistant" if text else "none"
        if role == "none" and complete and prov["mode"] == "pending":
            # The pane is done but its provider records reach the stored chat only on the
            # archive sweep's cadence: ask the archiver for this pane's pass now (this GET
            # itself still writes nothing) — the next read serves the reply.
            try:
                from runtime import loops as _loops
                _loops.request_reply_catchup(addr)
            except Exception:  # noqa: BLE001 — the sweep still delivers it
                pass
        # A provider-governed pane whose records this door cannot read yet (unbound, health-stopped,
        # another CLI) never takes the screen fallback below: its Conversation is owned by the
        # coordinator, and the screen parse is what put a previous turn's tool output into speech.
        if role == "none" and complete and prov["mode"] == "screen":
            # HARDENING (crew 2026-07-17_0002, live-test-B miss): the stored chat is written by the
            # 8s archive sweep from a plain SCREEN capture, so a finished reply can be missing here
            # while it is plainly visible in the pane — sweep lag, or a long reply whose block
            # header scrolled off the captured screen (the parser then sees a headerless tail and
            # yields nothing; observed live on an opencode story reply that /talk consequently
            # never spoke). Before answering "no reply", parse the LIVE screen with the SAME
            # dedicated parser; if that still yields nothing, re-parse WITH scrollback so a
            # scrolled-off reply is recovered. Read-only either way (nothing minted, nothing
            # written) — the sweep stays the store of record, and the hash is computed from the
            # text, so the page's per-turn dedupe is unaffected by which source answered.
            for cap_text in (
                holo_terminal.capture(addr) or "",
                holo_terminal.capture(addr, scrollback=config.LIVE_PANE_SCROLLBACK) or "",
            ):
                if not cap_text:
                    continue
                try:
                    fb_lines = parser(cap_text.splitlines(), include_tools=False)
                except Exception:
                    continue
                role, text = _latest_reply_from_lines(fb_lines)
                if role != "none":
                    reply_source = "screen"
                    break
        return {"role": role, "text": text, "source": source, "complete": complete,
                "covered": True, "turn": turn, "input_seq": _latest_user_input_seq(stamps),
                "reply_source": reply_source}

    out = {"role": "none", "text": "", "source": "none", "complete": True, "covered": False,
           "turn": ""}
    try:
        out.update(await asyncio.to_thread(_build))
    except Exception as exc:
        log.warning("/api/session_log/%s/latest_reply failed (%s)", addr, exc)
    text = out.get("text") or ""
    out["text"] = text
    out["hash"] = hashlib.sha1(text.encode("utf-8")).hexdigest()[:16] if text else ""
    return JSONResponse({"addr": addr, **out})

@pane_live_router.get("/api/pane/{addr}/input_log")
async def api_pane_input_log(addr: str, after: int = 0):
    """Read-only: the pane's COMMITTED human input events after seq ``after`` (ptyd's ledger).

    HologramChat follows the selected conversation with it: a clean ``direct_terminal`` event is
    a turn the operator typed in the terminal, so its reply may be spoken; a ``mixed`` event was
    joined with someone else's text and is never treated as anyone's turn. Machine traffic is
    never in the ledger. The ledger's ``seq`` is the identity — the reply's ``input_seq`` names it.

    Returns ``{ok, seq, first_seq, gap, session_started_at, events:[{seq, source, at, text,
    mixed?, sources?}], pending_chars?, pending_sources?}`` — or ``{ok:false}`` when the ledger
    cannot be read as the truth (never an empty answer that looks complete).
    """
    from observatory import ptyd_client
    try:
        after_seq = max(0, int(after or 0))
    except (TypeError, ValueError):
        after_seq = 0
    body = await asyncio.to_thread(ptyd_client.input_log, addr, after_seq)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "input ledger unavailable"},
                            status_code=503)
    keep = ("seq", "first_seq", "gap", "session_started_at", "pending_chars",
            "pending_sources")
    out = {"ok": True, **{k: body[k] for k in keep if k in body}}
    out["events"] = [{k: e[k] for k in ("seq", "source", "at", "text", "mixed", "sources")
                      if k in e} for e in body.get("events") or []]
    return JSONResponse(out)


@pane_live_router.get("/api/pane/{addr}/changes")
@_executors.admitted(_executors.admission("pane_changes"), ("addr",))
async def api_pane_changes(addr: str):
    """What code THIS pane's agent modified — read-only git changes SCOPED to this session.

    Returns {addr, ok, repo, cwd, head, files:[{status,path,edits}], diff, scoped,
    edited_total}. The agent's OWN transcript supplies which files it edited (Edit/Write/
    MultiEdit/NotebookEdit); the git diff/status are then restricted to exactly those paths
    so two agents sharing a cwd no longer show each other's changes. ``scoped`` is False
    (full working-tree diff) for a Codex pane or when no edits are attributable yet.
    Read-only (git query subcommands only). Degrades to empty on any error.
    """
    def _build():
        pid = holo_terminal.pane_pid(addr)
        # (pid, kind) resolution memoized per addr (~1s); the cwd read itself stays
        # a fresh /proc read every call so an agent's `cd` shows with no added lag.
        cwd = transcript_mod.cwd_for_addr(addr, pid)   # /proc-derived cwd (no agent-folder read)
        # Phase E: the per-agent edit scoping used to come from the agent's JSONL (edited_files),
        # which we no longer read. Fall back to the full working-tree git diff (scoped=False). The
        # screen-derived code_history store could re-supply scoping later if needed.
        return changes_mod.for_cwd(cwd, edits=[])

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:
        log.warning("/api/pane/%s/changes failed (%s)", addr, exc)
        data = {"ok": False, "repo": False, "cwd": "", "head": "", "files": [],
                "diff": "", "scoped": False, "edited_total": 0}
    data["addr"] = addr
    return JSONResponse(data)


# --- Phase D raw-records reader -----------------------------------------------
# Read the tool_calls / code_history files the archive sweep wrote. Same shared `chat_id`
# as chat_history, so we resolve the pane -> lookup_chat_id -> chat_id -> the file in
# config.TOOL_CALLS_DIR or config.CODE_HISTORY_DIR. Missing file -> empty list / "" (200,
# not 500). Fully guarded like the other /api/pane/... routes.
# READ-ONLY like _convo_from_history: lookup_chat_id NEVER mints. These were chat_for_pane, which
# minted a chat .md + pane/id registry rows for ANY addr — from a GET, which any web page can fire
# (security audit 2026-11-14, item 5). A pane with no chat yet has no records to show anyway; the
# archive sweep is what mints.
@pane_live_router.get("/api/pane/{addr}/tool_calls")
@_executors.admitted(_executors.admission("pane_tool_calls"), ("addr",))
async def api_pane_tool_calls(addr: str):
    """Read this pane's tool-call log: {addr, chat_id, calls:[{ts,tool,target,status}, ...]}.

    Reads ``config.TOOL_CALLS_DIR/<chat_id>.jsonl`` (one JSON object per line) and returns
    the parsed records. Missing file -> empty ``calls`` list. No writes; never raises.
    """
    def _build():
        from chat_history import store as chat_history
        chat_id = chat_history.lookup_chat_id(chat_history.resolve_pane(addr))   # never mints
        if not chat_id:
            return {"chat_id": "", "calls": []}
        path = Path(config.TOOL_CALLS_DIR) / f"{chat_id}.jsonl"
        calls: List[Dict[str, Any]] = []
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    calls.append({
                        "ts": rec.get("ts", ""),
                        "tool": rec.get("tool", ""),
                        "target": rec.get("target", ""),
                        "status": rec.get("status", ""),
                    })
        except OSError:
            calls = []
        return {"chat_id": chat_id, "calls": calls}

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/pane/%s/tool_calls failed (%s)", addr, exc)
        data = {"chat_id": "", "calls": []}
    data["addr"] = addr
    return JSONResponse(data)


@pane_live_router.get("/api/pane/{addr}/code_history")
@_executors.admitted(_executors.admission("pane_code_history"), ("addr",))
async def api_pane_code_history(addr: str):
    """Read this pane's code-change log: {addr, chat_id, markdown:"<raw text>"}.

    Reads ``config.CODE_HISTORY_DIR/<chat_id>.md`` (the raw markdown the writer stored).
    Missing file -> empty ``markdown``. No writes; never raises.
    """
    def _build():
        from chat_history import store as chat_history
        chat_id = chat_history.lookup_chat_id(chat_history.resolve_pane(addr))   # never mints
        if not chat_id:
            return {"chat_id": "", "markdown": ""}
        path = Path(config.CODE_HISTORY_DIR) / f"{chat_id}.md"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        return {"chat_id": chat_id, "markdown": text}

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/pane/%s/code_history failed (%s)", addr, exc)
        data = {"chat_id": "", "markdown": ""}
    data["addr"] = addr
    return JSONResponse(data)


@pane_live_router.get("/api/pane/{addr}/prompt")
@_executors.admitted(_executors.admission("pane_prompt"), ("addr",), last_good=False)
async def api_pane_prompt(addr: str):
    """Parse the on-screen choice prompt of a pane so the UI can offer clickable options.

    Read-only: captures the visible tail and runs ``holo_terminal.parse_prompt``. Returns
    {addr, asking: bool, options: [{n,label,selected}], current} — ``asking`` is False
    (and options empty) when the pane isn't showing a numbered menu. The UI uses
    ``current`` to answer via relative arrow-keys + Enter through the gated send.
    """
    def _build():
        text = holo_terminal.capture(addr, lines=config.PANE_VIEW_LINES)
        parsed = holo_terminal.parse_prompt(text)
        # require BOTH a numbered menu AND the prompt look, so ordinary numbered
        # output never shows the answer bar.
        if not parsed or not holo_terminal.is_prompt(text):
            return {"asking": False, "question": "", "options": [], "current": 0,
                    "multi": False, "submit": False}
        return {"asking": True, "question": parsed.get("question", ""),
                "options": parsed["options"], "current": parsed["current"],
                "multi": parsed.get("multi", False), "submit": parsed.get("submit", False)}

    try:
        data = await asyncio.to_thread(_build)
    except Exception as exc:
        log.warning("/api/pane/%s/prompt failed (%s)", addr, exc)
        data = {"asking": False, "options": [], "current": 0, "multi": False, "submit": False}
    data["addr"] = addr
    return JSONResponse(data)

# ---------------------------------------------------------------------------
# TRAIN-MODULE: 🗄 CLOSED SESSION HISTORY — a closed Closed-Sessions row's per-CLI parsed
# history files (chat/code/tool), read-only, beside 🚂 Train History. Mirrors the
# /api/train/history shape: no ``kind`` -> the row-level meta (has this session got any
# history, and which kinds); ``?kind=`` -> that kind's rendered entries. Both handlers only
# READ ``closed_session_history`` (itself a read-only sibling over ``chat_history.store`` +
# the code_history/tool_calls dirs), so no write-AST is added here.
# ---------------------------------------------------------------------------
@pane_live_router.get("/api/closed/session_history/{session_id}")
@_executors.admitted(_executors.admission("closed_session_history"), ("session_id", "kind"))
async def api_closed_session_history(session_id: str, kind: str = ""):
    """No ``kind``: ``{ok, session_id, chat_ids, kinds, has_history}``. With ``?kind=``:
    ``{ok, session_id, kind, entries, truncated, tail_limit}``. 400 on a malformed session
    id, 404 when a requested kind has nothing to show."""
    import closed_session_history as csh
    try:
        if kind:
            data = await asyncio.to_thread(csh.read_session_history, session_id, kind)
        else:
            data = await asyncio.to_thread(csh.session_meta, session_id)
    except csh.InvalidSessionId as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/closed/session_history/%s failed (%s)", session_id, exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if data is None:
        return JSONResponse({"ok": False, "error": "no history"}, status_code=404)
    return JSONResponse({"ok": True, **data})


def _closed_topic_rows(sids: list) -> dict:
    """``{sid: {topic, topic_source, name, primary_chat_id, chat_ids}}`` for a batch of closed
    sessions — the Closed Sessions list's per-row LABEL data, read-only.

    Two read-only sources, composed here because neither may reach into the other:
    ``closed_session_history`` supplies the chat-derived topic (its separation contract lets it
    read the chat stores ONLY), and for a session with no chat at all this falls back to the
    RECORDINGS REGISTRY row — its ``label``, else its cwd tail — via the recorder's meta-only
    reader (~one small JSON per sid; never ``list_recordings``, which reads every meta on disk).
    ``topic_source`` says which source won: ``message`` / ``cwd`` / ``label`` / ``rec_cwd`` /
    ``none``.

    The fallback text goes through ``closed_session_history``'s OWN ``_snippet``/``_cwd_tail``
    (same-codebase privates, the train_history.py precedent) so the one-line + ellipsis rule and
    the cwd-tail rule each have exactly one definition, whichever source a topic came from."""
    import closed_session_history as csh
    rows = csh.sessions_topics(sids)          # malformed ids are skipped, never raised
    for sid, row in rows.items():
        if row.get("topic"):
            continue
        meta = _recorder.get_recording_meta(sid) or {}
        label = " ".join(str(meta.get("label") or "").split())
        if label:
            row["topic"] = csh._snippet(label)
            row["topic_source"] = "label"
            continue
        tail = csh._cwd_tail(meta.get("cwd"))
        if tail:
            row["topic"] = csh._snippet(tail)
            row["topic_source"] = "rec_cwd"
    return rows


@pane_live_router.get("/api/closed/session_topics")
@_executors.admitted(_executors.admission("closed_session_topics"), ("sids",))
async def api_closed_session_topics(sids: str = ""):
    """Row labels for a comma-separated BATCH of closed session ids (the page of rows the list
    just rendered): ``{ok, sessions: {sid: {topic, topic_source, name, primary_chat_id,
    chat_ids}}}``. Bounded to ``closed_session_history.TOPIC_BATCH_MAX`` ids per call; unknown
    or malformed ids are simply absent from ``sessions`` (never a 400 — one bad id in a page of
    50 must not cost the page). Read-only."""
    import closed_session_history as csh
    wanted = [s.strip() for s in str(sids or "").split(",") if s.strip()]
    if not wanted:
        return JSONResponse({"ok": True, "sessions": {}, "count": 0})
    try:
        rows = await asyncio.to_thread(_closed_topic_rows, wanted[:csh.TOPIC_BATCH_MAX])
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/closed/session_topics failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    return JSONResponse({"ok": True, "sessions": rows, "count": len(rows)})


@pane_live_router.get("/api/closed/session_counts")
@_executors.admitted(_executors.admission("closed_session_counts"), ("sids",))
async def api_closed_session_counts(sids: str = ""):
    """Store BADGE counts for a comma-separated BATCH of closed session ids (the page of rows the
    list just rendered): ``{ok, sessions: {sid: {chat, tool, code}}}``. Its own route rather than a
    field on ``/api/closed/session_topics`` because counting scans the store FILES while the topics
    feed only head-reads them — the row LABELS must not wait on the badges. Same bound
    (``closed_session_history.TOPIC_BATCH_MAX``) and same "unknown ids are simply absent" rule.
    Read-only."""
    import closed_session_history as csh
    wanted = [s.strip() for s in str(sids or "").split(",") if s.strip()]
    if not wanted:
        return JSONResponse({"ok": True, "sessions": {}, "count": 0})
    try:
        rows = await asyncio.to_thread(csh.sessions_counts, wanted[:csh.TOPIC_BATCH_MAX])
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/closed/session_counts failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    return JSONResponse({"ok": True, "sessions": rows, "count": len(rows)})


@pane_live_router.get("/api/closed/session_store_file/{session_id}")
async def api_closed_session_store_file(session_id: str, kind: str = "", chat_id: str = ""):
    """⬇ Download the RAW store file behind one of a closed session's views.

    A thin read-only streamer over a file the stores already wrote — NEVER a file server: the
    path comes from ``closed_session_history.store_file``, which validates the session id, takes
    the chat_id from the pane REGISTRY (never from the request), and re-checks that the resolved
    path lives inside its configured store dir. Anything else is a 400/404 and no I/O.

    MULTI-FILE sessions: a pane whose process identity rolled owns several chat_ids, and the
    views aggregate across all of them — so this serves the NEWEST chat that has a file of that
    kind (never blindly ``chat_ids[0]``, which 404'd when the kind lived on an older sibling).
    ``X-Store-Files`` reports how many exist and ``X-Store-Chat-Ids`` names them, so the UI can
    say so; ``?chat_id=`` fetches a specific one — validated to be a chat this SESSION owns, so
    the parameter can never widen what is reachable.

    400 malformed session id or unknown kind · 404 nothing stored for this session+kind."""
    import closed_session_history as csh
    want = (kind or "").strip().lower()
    if want not in ("chat", "tool", "code"):
        return JSONResponse({"ok": False, "error": "kind must be chat|tool|code"}, status_code=400)

    def _resolve():
        return csh.store_file(session_id, want, chat_id), csh.store_files(session_id, want)

    try:
        path, every = await asyncio.to_thread(_resolve)
    except csh.InvalidSessionId as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/closed/session_store_file/%s failed (%s)", session_id, exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if path is None:
        return JSONResponse({"ok": False, "error": "no %s store for this session" % want},
                            status_code=404)
    media = "application/x-ndjson" if want == "tool" else "text/markdown"
    # the REGISTRY chat_ids, straight from store_files — never a filename stem: a named chat is
    # stored as ``<slug>_chat_<id>.md``, so a stem is not an id ``?chat_id=`` would accept
    # an agent-written transcript served from the dashboard origin: a download (filename=), and
    # inert if anything ever renders it (security audit 2026-11-14, item 1)
    from runtime.security_headers import inert_file_headers
    return FileResponse(path, media_type=media, filename=path.name,
                        headers={"X-Store-Files": str(len(every)),
                                 "X-Store-Chat-Ids": ",".join(cid for cid, _p in every),
                                 **inert_file_headers(media)})


# ONE SHARED /api/terminals BUILD (capacity card 2026-11-20_0001). Every open Terminal or Live tab
# polls this endpoint every 2-3 s, and each request used to run the whole per-pane pass on its own:
# at 25 panes the requests outran the server. Now one build at a time runs (single-flight), every
# request that arrives meanwhile waits for it, and its result is reused for this long after it
# completes. A pane's status therefore reaches a page at most ~1 s later than before.
#
# NEVER ACROSS A CHANGE MADE THROUGH THIS SERVER. A page that spawns, closes, sends or flips a
# setting re-reads this list at once and must see the change — a reused pre-close build would show
# the closed pane again, a pre-toggle one the old ✓. Every non-GET request bumps a generation as its
# response starts (``TerminalsFreshness`` below); a build from an older generation is neither
# reused nor joined. Changes made elsewhere (agents writing, engines spawning) reach the next build.
_TERMINALS_SHARED_TTL_S = float(os.environ.get("OBSERVATORY_TERMINALS_SHARED_TTL_S", "1.0"))
_terminals_shared: dict = {"result": None, "gen": -1, "done_at": 0.0, "task": None,
                           "task_gen": -1}
_terminals_generation = {"n": 0}


def invalidate_terminals_shared() -> None:
    """A change was made through this server: the next /api/terminals answer is a fresh build."""
    _terminals_generation["n"] += 1


class TerminalsFreshness:
    """Pure ASGI middleware: every non-GET http request invalidates the shared terminals build
    when its response STARTS — after the handler made its change, before the client can read the
    answer and poll again."""

    _READ_ONLY = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method", "GET").upper() in self._READ_ONLY:
            return await self.app(scope, receive, send)
        bumped = False

        async def send_and_invalidate(message):
            nonlocal bumped
            if not bumped and message.get("type") == "http.response.start":
                bumped = True
                invalidate_terminals_shared()
            await send(message)

        try:
            return await self.app(scope, receive, send_and_invalidate)
        finally:
            if not bumped:              # no response started (an error path): still invalidate
                invalidate_terminals_shared()


def _build_terminals_shared() -> dict:
    """Everything /api/terminals answers except the per-tab ``screen_tail`` (blocking; a worker).

    TALK-10: ``enumeration_ok`` says whether the pane list is a REAL enumeration. A failed /
    untrusted ptyd listing used to come back as a plain 200 ``terminals: []``, which a client
    cannot tell from "no panes", so /talk detached from its session on one hiccup. Clients keep
    their last list when it is false.

    Runs inside ``holo_terminal.session_scope()``: the per-pane status helpers reuse this build's
    one ptyd session list instead of downloading it again per pane.
    """
    clock = phase_timing.PassClock("terminals_build")
    with holo_terminal.session_scope():
        return _build_terminals_rows(clock)


def _build_terminals_rows(clock) -> dict:
    """The body of :func:`_build_terminals_shared` (the per-pane enrichment, unchanged)."""
    loop_cfg = loop_engine_settings.load_config()
    try:
        from operator_settings import store as _operator_settings
        pane_grid = dict(_operator_settings.load()["pane_grid"])
    except Exception as exc:  # noqa: BLE001 — settings trouble must not hide the pane list
        log.warning("pane_grid settings load failed (%s)", exc)
        from operator_settings.store import PANE_GRID_DEFAULTS
        pane_grid = dict(PANE_GRID_DEFAULTS)
    try:
        panes = holo_terminal.list_panes_rich()
    except Exception as exc:
        log.warning("list_panes_rich failed (%s)", exc)
        return {"terminals": [], "loop_engine_enabled": bool(loop_cfg.enabled),
                "pane_grid": pane_grid, "panes": None, "enumeration_ok": False,
                "generated_at": _iso_now(), "cacheable": False}
    clock.mark("list")
    enumeration_ok = bool(getattr(panes, "enumeration_ok", True))
    # pane_id -> pair unit metadata, from the held board (cheap, no extra ptyd calls).
    by_pane: Dict[str, Any] = {}
    for unit in _board.units.values():
        if getattr(unit, "kind", None) != "pair":
            continue
        pane = getattr(unit, "pane", None)
        pid = getattr(pane, "pane_id", None) if pane else None
        if pid:
            by_pane[pid] = unit
    # Pane-indexed display metadata for the crew and train badges. Both maps are cheap + cached
    # in their owning engines and quiet on any error so a registry hiccup never breaks the
    # terminals feed. The train map is display-only; loop ownership remains the separate map
    # below, because display follows the pane registry across every run state while ownership
    # retains its narrower live-run semantics.
    #
    # Both enrichments below are meaningful ONLY per-pane (the loop further down never runs
    # with an empty `panes`), so with zero ptyd sessions — the idle case this fast-path
    # targets — they are skipped outright rather than paying for registry reads whose answer
    # nothing will consult. Behavior-identical for the empty case: crew_info/train_info/
    # _loop_owners default to {} either way, which is exactly what an empty pane loop needs.
    crew_info: Dict[str, Any] = {}
    train_info: Dict[str, Any] = {}
    _loop_owners: Dict[str, str] = {}
    if panes:
        try:
            from crew import get_registry
            crew_info = get_registry().pane_crew_info()
        except Exception:
            crew_info = {}
        try:
            from conveyor_engine.pane_info import pane_train_info
            train_info = pane_train_info()
        except Exception:
            train_info = {}
        # Registered role panes of LIVE crew/train runs — the authoritative half of the loop
        # engine's ownership guard. Deliberately NOT crew_info above: that map includes DONE
        # crews so their panes keep their crew badge, whereas a finished crew no longer OWNS
        # its panes.
        try:
            from loop_engine import ownership as _loop_ownership
            _loop_owners = _loop_ownership.owned_pane_ids()
        except Exception:
            _loop_owners = {}
    # Load gallery bindings ONCE for the whole payload build.
    class _GalleryBindingsCache:
        def __init__(self):
            try:
                from gallery_store import store as _gs
                from operator_settings import store as _ops
                self._gstore = _gs
                self._bindings = _ops.effective_gallery_settings()["terminal_bindings"]
            except Exception:
                self._gstore = None
                self._bindings = {}
        def target_for(self, pane_id, command, agent_kind):
            if self._gstore is None:
                return "local", "fallback"
            return self._gstore.target_for_terminal(pane_id, command, agent_kind, self._bindings)
    _gallery_bindings_cache = _GalleryBindingsCache()
    try:
        from gallery_store import store as gstore
    except Exception:
        gstore = None
    clock.mark("enrich_setup")
    now_ts = _now().timestamp()
    out: List[dict] = []
    hermes_config = None   # the Hermes config, read once per payload and only if a Hermes row exists
    for p in panes:
        pid = p.get("pane_id") or ""
        key = pid or p.get("addr")
        state = ""
        since_s = None
        finished_s = None
        visual_state = "idle"
        visual_since_s = None
        visual_reason = "state_unavailable"
        try:
            refresh_provider = getattr(_pane_state, "refresh_provider_signal", None)
            if refresh_provider is not None:
                refresh_provider(
                    key, now_ts, kind=(p.get("agent_kind") or ""),
                    dead=bool(p.get("dead")))
            current = _pane_state.current_state(key, now_ts)
            state = current["state"]
            since_s = current["since_s"]
            finished_s = current["finished_s"]
            visual_state = current["visual_state"] or "idle"
            visual_reason = current["visual_reason"] or "state_unavailable"
            visual_since_s = current["visual_since_s"]
        except Exception:
            state = ""
        row = dict(p)
        row["lifecycle_state"] = (
            ("closed" if p.get("close_requested_at") else "crashed")
            if bool(p.get("dead")) else str(p.get("lifecycle_state") or "open"))
        row["state"] = state
        row["raw_state"] = state
        row["since_s"] = since_s
        row["finished_s"] = finished_s
        row["visual_state"] = visual_state
        row["visual_since_s"] = visual_since_s
        row["visual_reason"] = visual_reason
        # The pane SNAPSHOT (not just the id) is required: without cwd the ownership guard
        # cannot run, and this row would advertise keep_alive=true for a crew/train-owned pane
        # that /api/loop_engine's `watched` correctly excludes — the ✓ would lie.
        _snap = _LoopPaneSnapshot(pane_id=pid, cwd=str(p.get("cwd") or ""),
                                  owned_by=_loop_owners.get(pid, ""))
        row["keep_alive"] = bool(loop_engine_enrollment.is_keep_alive(pid, loop_cfg, _snap))
        # WHICH engine owns this pane ("crew" / "train" / ""), so the ✓ tag can explain why an
        # owned pane is skipped by auto-enroll and that ticking it is an explicit override.
        row["keep_alive_owner"] = loop_engine_enrollment.owner_of(_snap) or ""
        # talk_kind stays the LEGACY value None: the pre-2026-07-27 row called the raw resolver
        # with the pane_id (a ptyd session id, never an OS pid), whose walk could never
        # resolve, so the value was ALWAYS None. Exposing a real-pid result would change the
        # payload and activate the /talk node→codex gating (a behaviour change for its own
        # card).
        # NO /proc WALK HERE (capacity card 2026-11-20_0001). This loop used to run the
        # transcript module's memoized agent-process resolver per pane and discard the
        # answer. That walk reads every /proc/<pid>/stat on the machine (~18 ms per pane at
        # ~1,000 processes, far worse under GIL contention), and its only side effect was
        # warming a 1 s memo that /api/session_log and latest_reply refill themselves on a
        # miss — they call agent_process_for directly, so they get the same answer, at most
        # one walk fresher.
        row["talk_kind"] = None
        unit = by_pane.get(pid)
        if unit is not None:
            row["session_id"] = getattr(unit, "id", None)
            row["goal"] = getattr(unit, "goal", None)
            row["status_col"] = getattr(unit, "status_col", None)
        else:
            row["session_id"] = None
            row["goal"] = None
            row["status_col"] = None
        ci = crew_info.get(pid)
        row["crew_role"] = ci.get("role_token") if ci else None   # e.g. "coder"
        row["crew_pos"] = ci.get("pos") if ci else None            # 1-based position in the crew order
        row["crew_total"] = ci.get("total") if ci else None        # crew size
        row["crew_id"] = ci.get("crew_id") if ci else None
        if (row.get("agent_kind") or "") == "hermes":
            # WHAT THIS HERMES PANE REALLY RUNS — "hermes · LOCAL LLM · strata-qwen38" — from
            # its last swept status footer + ~/.hermes/config.yaml + llmr's status (read-only,
            # observatory/hermes_pane_tag.py). Only Hermes rows carry these keys; every other
            # kind's row is unchanged. A failure leaves the plain header, never a guessed tag.
            try:
                if hermes_config is None:
                    from conveyor_engine.calibration import hermes_local
                    hermes_config = hermes_local.read_config()
                tag = hermes_pane_tag.pane_tag(pid, hermes_config)
            except Exception as exc:  # noqa: BLE001
                log.warning("hermes pane tag failed for %s (%s)", pid, exc)
                tag = None
            row["pane_tag"] = tag.get("label") if tag else None
            row["pane_model"] = tag
            row["hermes_approval"] = bool(hermes_pane_tag.seen(pid).get("approval"))
        ti = train_info.get(pid)
        # ``train_owner`` is payload data (not renderer vocabulary) so the same span can print
        # a later chart owner such as Foundry or Hub without a train-specific JS branch.
        # 🛤 the lane the run rides names the train: "Train 2" ⇒ badge "Train 2 CO".
        row["train_owner"] = f"Train {ti.get('lane') or 1}" if ti else None
        row["train_role"] = ti.get("role") if ti else None
        row["train_pos"] = ti.get("pos") if ti else None
        row["train_total"] = ti.get("total") if ti else None
        row["train_run_id"] = ti.get("run_id") if ti else None
        row["train_card"] = ti.get("card_slug") if ti else None
        row["train_status"] = ti.get("status") if ti else None
        if not ti:
            # Any other pane OWNER that tagged its own environment (2026-11-11 — Space Hub
            # is the first: "Space Hub 01"). Generic: see observatory/pane_owner_tags.py.
            ot = pane_owner_tags.tags_for(p.get("pid"))
            if ot:
                row["train_owner"] = ot["owner"]
                row["train_role"] = ot["role"]
                row["train_pos"] = ot["pos"]
                row["train_total"] = ot["total"]
                row["train_run_id"] = ot["run"] or None
                row["train_card"] = ot["detail"] or None
        try:
            media_target_id, binding_source = _gallery_bindings_cache.target_for(
                pid, row.get("command", ""), row.get("agent_kind", ""))
            media = gstore.resolved_media(media_target_id, visual_state)
            row["media_target_id"] = media_target_id
            row["media_set_id"] = media.pop("set_id", None)
            row["media_binding_source"] = binding_source
            row["media"] = media
        except Exception as exc:
            row["media_target_id"] = None
            row["media_set_id"] = None
            row["media_binding_source"] = "fallback"
            row["media"] = {"photo_url": None, "video_url": None,
                            "fallback_from": None, "asset_revision": None}
        out.append(row)

    clock.mark("rows")
    clock.finish(panes=len(panes))
    return {"terminals": out, "loop_engine_enabled": bool(loop_cfg.enabled),
            "pane_grid": pane_grid, "panes": panes, "enumeration_ok": enumeration_ok,
            # An untrusted listing is handed to the requests that joined this build and never
            # reused: the next request asks ptyd again, as it always did.
            "generated_at": _iso_now(), "cacheable": enumeration_ok}


def _run_terminals_build() -> dict:
    """``_build_terminals_shared`` with the route's historical failure answer (never raises)."""
    try:
        return _build_terminals_shared()
    except Exception as exc:
        log.warning("/api/terminals failed (%s)", exc)
        from operator_settings.store import PANE_GRID_DEFAULTS
        return {"terminals": [], "loop_engine_enabled": False,
                "pane_grid": dict(PANE_GRID_DEFAULTS), "panes": None, "enumeration_ok": False,
                "generated_at": _iso_now(), "cacheable": False}


async def _terminals_shared_result() -> dict:
    """The shared build: reused for ``_TERMINALS_SHARED_TTL_S`` after it completes, and joined by
    every request that arrives while one is running (single-flight). A failed or untrusted build is
    handed to the requests that joined it and never reused after that.

    STRICTLY ONE BUILD AT A TIME. A request needs a build at least as new as the generation it
    arrived in. When the running build is older (a change landed after it started), the request
    waits for it to finish and then starts — or joins — the next one; it never runs a second
    builder beside it."""
    st = _terminals_shared
    arrival = _terminals_generation["n"]
    loop = asyncio.get_running_loop()
    while True:
        res = st["result"]
        if res is not None and st["gen"] >= arrival \
                and time.monotonic() - st["done_at"] < _TERMINALS_SHARED_TTL_S:
            return res
        task = st["task"]
        if task is not None and task.get_loop() is not loop:
            task = None                       # left behind by another event loop (tests)
        if task is not None and st["task_gen"] >= arrival:
            return await asyncio.shield(task)
        if task is not None:
            # An older build is running: let it finish, never run beside it.
            try:
                await asyncio.shield(task)
            except Exception:  # noqa: BLE001 — its failure is its own joiners' answer
                pass
            continue
        gen = _terminals_generation["n"]
        # A build runs as its OWN task: a caller that disconnects (and is cancelled) must not
        # cancel the build the other callers are waiting on — hence the shield.
        task = loop.create_task(asyncio.to_thread(_run_terminals_build))
        st["task"], st["task_gen"] = task, gen

        def _settle(done: "asyncio.Task", gen: int = gen) -> None:
            # Runs before any waiter resumes (it is the task's first done-callback).
            if st["task"] is done:
                st["task"] = None
            if not done.cancelled() and done.exception() is None:
                result = done.result()
                if result.get("cacheable") and gen >= st["gen"]:
                    st["result"], st["gen"], st["done_at"] = result, gen, time.monotonic()

        task.add_done_callback(_settle)
        return await asyncio.shield(task)


def _reset_terminals_shared() -> None:
    """Forget the shared build (tests; an operator never needs it — it expires in a second)."""
    _terminals_shared.update(result=None, gen=-1, done_at=0.0, task=None, task_gen=-1)


@pane_live_router.get("/api/terminals")
async def api_terminals(detached: str = ""):
    """LIVE page data: every active ptyd session, enriched for display.

    Returns ALL sessions from ptyd (agent and shell alike) so an open window is never
    invisible. Each session is enriched with:
      * ``state`` — PROCESSING/IDLE/WAITING from the shared PaneState tail heuristic
        (best-effort; a capture failure leaves it "").
      * ``lifecycle_state`` — ``open``, ``closed`` (ptyd was asked to end it) or ``crashed``
        from ptyd's process-exit truth.
      * ``session_id``/``goal``/``status_col`` — cross-referenced from the held board when
        this pane_id is the live pane of a pair unit (a label nicety; never needed to show it).

    The enriched list is ONE shared build (single-flight, reused for ~1 s): the Terminal tab, the
    Live tab and every other poller get the same rows instead of each paying a per-pane pass.
    Only ``screen_tail`` (this tab's detached panes) is computed per request.
    """
    requested_screens = _requested_screen_ids(detached)
    shared = await _terminals_shared_result()
    panes = shared.get("panes")
    screen_tail: dict[str, str] = {}
    if panes is not None:
        if requested_screens:
            screen_tail = await asyncio.to_thread(_screen_tails_for, panes, requested_screens)
        else:
            # Nothing to render: only the cache pruning for panes that left (no I/O).
            screen_tail = _screen_tails_for(panes, requested_screens)
    return JSONResponse({
        "terminals": shared["terminals"],
        "generated_at": shared["generated_at"],
        "loop_engine_enabled": shared["loop_engine_enabled"],
        "pane_grid": shared["pane_grid"],
        "screen_tail": screen_tail,
        "enumeration_ok": shared["enumeration_ok"],
    })
