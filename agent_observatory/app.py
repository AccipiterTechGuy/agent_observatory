"""agent_observatory — FastAPI app: routes + WebSocket + background poller.

A strictly READ-ONLY observer for agent sessions. This module wires the HTTP/WS
surface on top of the pure parsers (``observatory.normalize``), the ptyd adapter
(``observatory.holo_terminal``), and the assembly/diff core (``observatory.snapshot``).

HARD INVARIANTS (enforced by a startup self-check, below):
  * Every file ``open`` is mode ``'r'`` / ``'rb'``. No write/append/x/+ anywhere.
  * The only subprocesses ever run are optionally ``git ... status --porcelain``.
    Terminal I/O goes through ptyd (loopback HTTP) — no subprocess, no file writes.
  * This process never drives an agent directly, never runs a launcher script, and
    never writes under any skill's tmp working area.

The server binds ``config.HOST`` (127.0.0.1) + ``config.PORT`` (env-driven, default 8031); the bind
itself is performed by ``restart_observatory.sh`` (``uvicorn app:app``). This
module only exposes the ASGI ``app`` object.

Degrade, never crash: every route and the background poller wrap their work in
try/except so one bad unit/file/ptyd hiccup never takes down the board.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# --- Make the package importable regardless of cwd --------------------------
# uvicorn is launched as ``app:app`` from the package dir, so this file's parent
# is the package root and ``observatory/`` is a sibling subpackage. Ensure the
# package root is on sys.path so ``import observatory.*`` resolves whether we are
# run from the package dir, a parent dir, or systemd.
_PKG_ROOT = Path(__file__).resolve().parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from observatory import config
from observatory import holo_terminal
from observatory import transcript as transcript_mod
from observatory import changes as changes_mod
# `voice_status` is imported by api/voice.py (A7), the only consumer; it is still
# re-exported here as `app.voice_status_mod` so the original spelling keeps resolving.
from observatory import voice_status as voice_status_mod
from observatory import hermes_transcript as hermes_transcript_mod
from observatory import grok_transcript as grok_transcript_mod
from observatory import kimi_transcript as kimi_transcript_mod
from observatory import qwen_transcript as qwen_transcript_mod
from observatory import antigravity_transcript as antigravity_transcript_mod
from observatory import claude_transcript as claude_transcript_mod
from observatory import codex_transcript as codex_transcript_mod
from observatory import opencode_screen as opencode_screen_mod
from observatory import wavefront_transcript as wavefront_transcript_mod
# The pane recorder is a SIBLING package (like crew/): it owns ALL of its filesystem
# writes, so importing it + calling its functions adds ZERO write-AST to this read-only
# module. The startup self-check only scans app.py + observatory/**, api/**, runtime/** (S1/S12), never recorder/.
from recorder import store as _recorder
from loop_engine import enrollment as loop_engine_enrollment
from loop_engine import runner as loop_engine_runner
from loop_engine import settings as loop_engine_settings
from api.gallery import gallery_router, _gallery_holochat_avatars
# A5: the Crew orchestration + Holy Center route categories. `_crew_prompt_boxes_state`
# and `_holy` are re-exported here under their original names so any existing
# `app.<name>` call site (and any test that patches one) keeps working unchanged.
from api.crew import crew_router, _crew_prompt_boxes_state
from api.holy import holy_router, _holy
# A6: the Crew Train + the service self-restart route categories. The train helpers
# and `_RESTART_SCRIPT`/`_fork_restart_observatory` are re-exported here under their
# original names so any existing `app.<name>` call site keeps working unchanged.
from api.train import train_router, _train_body, _train_delegate, _train_prompts_state
from api.system import system_router, _RESTART_SCRIPT, _fork_restart_observatory
from api.update import update_router
# A7: the local image picker, the Research corpus, and the voice-in readiness probe.
# The picker's `_HOME`/`_IMAGE_EXTS`/`_safe_dir` and research's `_REPO_ROOT`/
# `_RESEARCH_ROOTS` + `_research_*` helpers are re-exported here under their original
# names so any existing `app.<name>` call site keeps working unchanged. These are
# RE-EXPORTS, not the live bindings the handlers read: a test that needs to redirect
# the picker's HOME or the research roots must patch `api.fs` / `api.research`.
from api.fs import fs_router, _HOME, _IMAGE_EXTS, _safe_dir
from api.research import (
    research_router,
    _REPO_ROOT,
    _RESEARCH_ROOTS,
    _research_roots_resolved,
    _research_rel,
    _research_resolve_file,
    _research_resolve_deletable,
    _research_hub_root,
    _parse_multipart,
    _extract_upload_parts,
)
from api.voice import voice_router
# Voice credits / third-party licences (/credits/voice + /api/voice/licenses) — read-only.
from api.credits import credits_router
from api.voice_service import voice_service_router
# A8: the GCG avatar-head catalog, the server-rendered pages, the workflow units and
# the two WebSockets. Their module-local helpers are re-exported here under their
# original names so any existing `app.<name>` call site keeps working unchanged. These
# are RE-EXPORTS, not the live bindings the handlers read: a test that needs to
# redirect the head catalog must patch `api.gcg_gallery._HEADS_DIR`.
from api.gcg_gallery import (
    gcg_gallery_router,
    _HEADS_DIR,
    _HEAD_SLUG_RE,
    _head_file_url,
    _clean_head_filename,
    _head_voice,
    _safe_head_asset,
)
from api.pages import pages_router, _PLAN_TOMBSTONE
# desktop Head Station status (card §5 web cutover): ONE read-only endpoint,
# /api/head_station/status — file checks only, no writes, no subprocess.
from api.head_station import head_station_router
from api.gamecraft_foundry import gamecraft_foundry_router
from api.space_hub import space_hub_router
from api.workflows import workflows_router, _find_unit
from api.ws import ws_router
# A10: the History panel (browse/rename/delete/inject a past chat) and the pane-recording
# browser. Their module-local helpers are re-exported here under their original names so
# any existing `app.<name>` call site keeps working unchanged. These are RE-EXPORTS, not the
# live bindings the handlers read — a test that stubs the LAB compactor must patch
# `api.chat_history._lab_compact`, not `app._lab_compact`, and the session-log lane's
# `_screen_parser_for`/`_parse_recorded` are now imported straight from `api.recordings`
# by `api/pane_live.py` (A11).
from api.chat_history import (
    chat_history_router,
    _live_pane_ids,
    _PASTE_START,
    _PASTE_END,
    _LabUnavailable,
    _lab_compact,
    _compaction_text,
)
from api.recordings import recordings_router, _screen_parser_for, _parse_recorded
# A11 (last Track-A card): the LIVE PANE — reading it (api/pane_live.py) and acting on it
# (api/pane_actions.py). The pane-read helpers + their caches are re-exported here under
# their original names so every existing `app.<name>` call site keeps working unchanged
# (`app._CONVO_CACHE.clear()` reaches the SAME dict the handlers use, and
# `app.api_session_log(...)` is still callable). `_convo_from_history` and
# `_session_log_chat_sig` are RE-EXPORTS, not the live bindings: a test that stubs either
# must patch `api.pane_live`, or the handlers keep calling the real one.
from api.pane_live import (
    pane_live_router,
    api_pane,
    api_session_log,
    api_session_log_latest_reply,
    api_pane_changes,
    api_pane_tool_calls,
    api_pane_code_history,
    api_pane_prompt,
    api_closed_session_history,
    api_terminals,
    _CHAT_WRITE_POOL,
    _chat_write_inflight,
    _chat_write_guard,
    _PTY_PARSE_CACHE,
    _PTY_PARSE_CACHE_MAX,
    _CONVO_CACHE,
    _CONVO_CACHE_MAX,
    _convo_from_history,
    _convo_from_history_with_turns,
    _session_log_chat_sig,
    _cached_pty_parse,
    _USER_MARK,
    _ASST_MARK,
    _no_conversation,
    _latest_reply_from_lines,
)
from api.pane_actions import pane_actions_router
from api.attachments import attachments_router
from api.pane_scrollback import pane_scrollback_router
from api.heads import heads_router

log = logging.getLogger("agent_observatory")
if not log.handlers:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# Quiet the routine-traffic narrators: httpx/httpcore log ONE INFO line per obs->ptyd
# call, which at dashboard poll cadence is ~50 KB/min of zero-information churn
# (2026-06-11: 99.98% of a 55 MB obs_suite.log was these + uvicorn access lines, with
# ZERO warnings/errors). WARNING+ still passes, so real failures stay loud. The
# uvicorn access log is disabled at the launcher (--no-access-log) for the same reason.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# --- Transcript turn assembly / dedup / Hermes cache (A9) --------------------
# The ~436-line merge block moved VERBATIM to observatory/transcript_merge.py (one
# category: screen captures -> stable conversation). Re-exported here under the
# original names so every existing `app.<name>` call site — and the tests that
# reach for `app._HERMES_TRANSCRIPT_CACHE` / `app._merge_transcript_lines` — keep
# working unchanged. These are RE-EXPORTS of the very objects the helpers use
# (same module, same dict), so `.clear()` on the cache and monkeypatching
# `app._recorder` / `app.transcript_mod` attributes still reach the live bindings.
from observatory.transcript_merge import (
    _HERMES_TRANSCRIPT_CACHE_TTL_S,
    _HERMES_TRANSCRIPT_CACHE,
    _HERMES_RECORDER_FOOTER_RE,
    _HERMES_RECORDER_BORDER_RE,
    _HERMES_RECORDER_CONTROL_RE,
    _HERMES_RECORDER_SPINNER_RE,
    _TRANSCRIPT_MARKER_RE,
    _COMPACT_SCAN_BACK,
    _norm_ws_cache,
    _hermes_cache_key,
    _hermes_session_token,
    _transcript_turns,
    _turn_key,
    _turn_marker,
    _turn_body_key,
    _norm_ws,
    _turn_compatible,
    _merge_compatible_turn,
    _flatten_turns,
    _compact_turns,
    _grok_clean_convo,
    _antigravity_clean_convo,
    _merge_transcript_lines,
    _hermes_cache_polluted,
    _remember_hermes_transcript,
    _cached_hermes_transcript,
    _hermes_recorder_salvage,
)


# ---------------------------------------------------------------------------
# Startup self-check — prove this package is a passive observer.
# ---------------------------------------------------------------------------
# The scan/check logic lives in runtime/guard.py (moved verbatim); re-exported
# here under their original names so existing call sites (app._self_check_sources,
# app._runtime_sources, app._scan_ast_for_mutation) keep working unchanged.
from runtime.guard import (
    _scan_ast_for_mutation,
    _runtime_sources,
    _self_check_sources,
    _READONLY_SHUTIL_ATTRS,
)

# Run the self-check at import time so an unsafe build never even constructs the
# app. If it raises, uvicorn's import of ``app:app`` fails loudly (intended).
_self_check_sources(_PKG_ROOT)


# ---------------------------------------------------------------------------
# App + templates + static
# ---------------------------------------------------------------------------
# The archive sweep's change-watcher (``_archive_watch``) moved to runtime/loops.py with the
# archiver itself (A4); it is re-exported below under its original name.
#
# The chat-write pool, the parse/convo caches and the three pane-read helpers
# (_convo_from_history, _session_log_chat_sig, _cached_pty_parse) moved WITH their only
# callers, the pane-read routes, to api/pane_live.py (A11); they are re-exported below.


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Start the background poller + mtime safety-net; cancel them on shutdown.

    Re-affirms the read-only self-check at runtime startup (belt and suspenders —
    it already ran at import time). Replaces the deprecated ``@app.on_event`` hooks.
    """
    _self_check_sources(_PKG_ROOT)   # raises -> startup aborts (intended)
    try:
        from operator_settings import store as _operator_settings
        timeout_s = _operator_settings.apply_to_config(config)
        log.info("operator settings loaded (crew all-aboard %.0fs)", timeout_s)
    except Exception as exc:  # noqa: BLE001
        log.warning("operator settings unavailable (%s)", exc)
    # Rebuild the live-crew index from disk ONCE at boot: a crash can leave it stale (or, on a
    # pre-index deploy, missing entirely), and the ownership guard's never-miss-a-live-crew rule
    # depends on it starting correct. This is the one place an O(all-crews) scan is acceptable —
    # every read after this is O(live) (crew/manifest.py rebuild_live_index).
    #
    # GHOST-RECONCILE: a crew whose engine died mid-run (crash/restart) without writing a
    # terminal status is stuck LIVE forever unless checked against ground truth. ptyd OUTLIVES
    # an obs restart, so its live session ids are ground truth for "is this crew's pane really
    # still there" — pass them in so rebuild_live_index can reconcile a crew whose recorded
    # panes are ALL gone. `_live_ids = None` on any ptyd-fetch failure is what makes this
    # fail-safe: an unreachable ptyd reconciles nothing (see rebuild_live_index's guard 1).
    try:
        from crew import manifest as _crew_manifest
        try:
            from observatory import ptyd_client
            _sessions = ptyd_client.list_sessions_checked()
            _live_ids = {s["id"] for s in _sessions} if _sessions is not None else None
        except Exception:  # noqa: BLE001 — ptyd down must never block boot or skip reconcile-off
            _live_ids = None
        _live, _ghosts = _crew_manifest.rebuild_live_index(live_pane_ids=_live_ids)
        log.info("crew live-index rebuilt at boot (%d live, %d ghost reconciled)",
                 len(_live), _ghosts)
    except Exception as exc:  # noqa: BLE001
        log.warning("crew live-index rebuild failed at boot (%s)", exc)
    # Capacity card 2: the timed reads executor (the loop's default) and the event-loop lag
    # monitor. The sends and background lanes are module-level pools (runtime/executors.py).
    from runtime import executors as _executors
    _executors.install()
    _tasks.append(asyncio.create_task(_poller_loop()))
    # Background chat-history archiver: captures durable-source turns plus completed
    # terminal-derived replies even when the pane is never opened in the UI.
    _tasks.append(asyncio.create_task(_chat_history_archiver_loop()))
    # Crew boot auto-resume (feature 2, §7c): reconstruct each still-running crew and
    # auto-drive engine-B crews whose SU is idle. Runs ONCE at boot, fully guarded.
    _tasks.append(asyncio.create_task(_crew_autoresume()))
    _tasks.append(asyncio.create_task(loop_engine_runner.supervisor_loop(gather_panes)))
    # Crew Train T3 AUTO-FEED: the conveyor engine's OWN supervisor loop, started beside
    # loop_engine's — toggle-armed (crew_train.autofeed, default OFF) and read per-tick, so
    # flipping the Settings checkbox needs no restart. Departs 🚉 ON RAILS cards by itself
    # when armed; a no-op tick loop otherwise. conveyor_engine/ is a sibling TRAIN package
    # (never crew/) — see docs/archive/CREW_TRAIN_PLAN.md "THE CONVEYOR ENGINE".
    from conveyor_engine import autofeed as _train_autofeed
    _tasks.append(asyncio.create_task(_train_autofeed.autofeed_loop()))
    try:
        yield
    finally:
        # cancel any running crew engines first (no final keystroke into a live pane)
        try:
            from crew import get_registry
            await get_registry().shutdown()
        except Exception:  # noqa: BLE001
            pass
        for t in _tasks:
            t.cancel()
        for t in _tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        _tasks.clear()
        try:
            await _executors.uninstall()
        except Exception:  # noqa: BLE001
            pass


app = FastAPI(title="agent_observatory", docs_url=None, redoc_url=None, lifespan=_lifespan)

# Loopback request guard (Host + Origin): blocks DNS-rebinding and cross-site POST/WebSocket
# abuse of this auth-less loopback service — see runtime/request_guard.py.
from runtime.request_guard import LoopbackGuard  # noqa: E402
app.add_middleware(LoopbackGuard)
# Any change made through this server (a non-GET request) makes the next /api/terminals answer a
# fresh build instead of the ~1 s shared one (capacity card 2026-11-20_0001; api/pane_live.py).
from api.pane_live import TerminalsFreshness  # noqa: E402
app.add_middleware(TerminalsFreshness)
# Response security headers on EVERY response — nosniff, Referrer-Policy, framing, a CSP for
# pages and an inert sandbox CSP for everything else (security audit 2026-11-14, items 1 + 7;
# see runtime/security_headers.py). Wrapped around the WHOLE app, not add_middleware(): it must
# sit outside Starlette's own ServerErrorMiddleware (its 500 for an unhandled exception skipped
# the headers before) and outside the guard and _no_stale_static below — every answer gets them.
from runtime.security_headers import SecurityHeaders, wrap_outermost  # noqa: E402
wrap_outermost(app, SecurityHeaders)

# Process-lifetime singletons + frontend asset plumbing live in runtime/state.py
# (moved verbatim, A3 architecture refactor); re-exported here under their original
# names so every existing call site (app._board, app.templates, app._asset_v,
# app._pane_state, app._session_store, app._tasks, app._now/_iso_now, app.Board)
# keeps working unchanged. Imported here (before the static mount below) because the
# mount reads _STATIC_DIR at module-import time.
from runtime.state import (
    _tasks,
    _TEMPLATES_DIR,
    _STATIC_DIR,
    _HEAD_ANIMATOR_DIR,
    templates,
    _pane_state,
    _session_store,
    _now,
    _iso_now,
    _asset_v,
    Board,
    _board,
)

# The background loops (poller + archiver + crew boot auto-resume) and the passes they
# drive live in runtime/loops.py (moved verbatim, A4 architecture refactor); re-exported
# here under their original names so every existing call site keeps working unchanged —
# `_lifespan` below (which STAYS in app.py, with its 5 ORDERED _tasks.append), the
# /api/loop_engine routes' `gather_panes()`, and the tests that patch app._poller_loop /
# app._chat_history_archiver_loop / app._crew_autoresume before entering the lifespan.
from runtime.loops import (
    _archive_watch,
    _sync_code_and_tools,
    _archive_chat_history_once,
    _chat_history_archiver_loop,
    _build_snapshot_safe,
    _history_pass,
    _pane_state_pass,
    gather_panes,
    _poll_once,
    _poller_loop,
    _crew_autoresume,
)

# Mount static read-only. Tolerate a not-yet-populated dir so the app still boots
# during a partial/parallel build.
try:
    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    else:
        log.warning("static dir %s missing — /static not mounted", _STATIC_DIR)
except Exception as exc:  # never let a static-mount issue abort startup
    log.warning("could not mount /static (%s)", exc)

# --- Gallery API (extracted api/gallery.py, A2 architecture refactor) --------
# Core routes (unlike LLM Lab below): mount unconditionally so a broken import
# fails startup loudly instead of silently dropping /api/gallery/* from a live service.
app.include_router(gallery_router)

# --- Crew orchestration + Holy Center (extracted api/crew.py + api/holy.py, A5) ---
# Core routers, same rule as the gallery above: mount UNCONDITIONALLY. The optional
# LLM Lab mount below is wrapped in try/except on purpose; never copy that onto a core
# router — a silently-skipped core router is a live service missing /crew and /api/holy/*.
app.include_router(crew_router)
app.include_router(holy_router)

# --- Crew Train + service self-restart (extracted api/train.py + api/system.py, A6) ---
# Core routers again: mounted UNCONDITIONALLY, never behind the optional-router
# try/except below (a silently-skipped core router = a live service with no /train).
app.include_router(train_router)
app.include_router(system_router)
app.include_router(update_router)

# --- Image picker + Research corpus + voice-in readiness (api/fs.py, api/research.py,
# --- api/voice.py, A7) -------------------------------------------------------
# Core routers again: mounted UNCONDITIONALLY, never behind the optional-router
# try/except below (a silently-skipped core router = a live service with no /research).
app.include_router(fs_router)
app.include_router(research_router)
app.include_router(voice_router)
app.include_router(credits_router)
# HologramChat speaking engines: readiness + the allowlisted install/start door (api/voice_service.py
# validates; suite_control.voice_ops owns every mutation, outside the read-only scanned set)
app.include_router(voice_service_router)

# --- Avatar heads + pages + workflow units + the WebSockets (api/gcg_gallery.py,
# --- api/pages.py, api/workflows.py, api/ws.py, A8) ---------------------------
# Core routers again: mounted UNCONDITIONALLY, never behind the optional-router
# try/except below (a silently-skipped core router = a live service whose every page,
# including the Live board at /, is a 404). Router mount order does not decide which
# handler answers: no path here overlaps another router's, and the one dynamic segment
# that could shadow — /head_animator/{path:path} — is confined to its own prefix.
app.include_router(gcg_gallery_router)
app.include_router(head_station_router)
app.include_router(pages_router)
app.include_router(space_hub_router)
app.include_router(gamecraft_foundry_router)
app.include_router(workflows_router)
app.include_router(ws_router)

# --- Chat history + pane recordings (api/chat_history.py, api/recordings.py, A10) ---
# Core routers, mounted unconditionally like the block above. Neither path overlaps another
# router's: /api/chat_history{,/{chat_id}} and /api/recordings are literal prefixes, and
# /recordings/{sid} is the only route in its own top-level segment.
app.include_router(chat_history_router)
app.include_router(recordings_router)

# --- The live pane: reads + actions (api/pane_live.py + api/pane_actions.py, A11) ---
# Core routers, mounted UNCONDITIONALLY like every block above — never behind the optional
# LLM Lab try/except below, since a silently-skipped router here is a live service whose
# Live board has no /api/terminals and whose send box cannot type into a pane. The two
# halves share the /api/pane/{addr} prefix but no path: pane_live owns the GETs, pane_actions
# the POST sub-paths (/send, /close, /stop), so mount order decides nothing.
app.include_router(pane_live_router)
app.include_router(pane_actions_router)
# screenshot paste/drop: upload + thumbnail (api/attachments.py); the send stays in pane_actions
app.include_router(attachments_router)
app.include_router(pane_scrollback_router)   # GET /api/pane/{addr}/scrollback (read-only)

# --- The floating heads' own API (api/heads.py, docs/heads_api.md) ---------------------
# Core router, mounted UNCONDITIONALLY: every /api/heads/* route delegates to a handler mounted
# above (pane reads/actions, /api/talk/heads, /api/holy/chat, the Lab), so a heads app can never
# see a different reply or guard than /talk. Its prefix overlaps no other router's.
app.include_router(heads_router)

# --- Unified run progress for the desktop pet (read-only) ---------------------
# GET /api/run-progress — normalizes Crew / Crew Train / Space Hub run state
# from the in-process stores (no loopback HTTP).  api/run_progress.py is
# strictly read-only; runtime/guard.py would refuse to boot it otherwise.
from api.run_progress import run_progress_router  # noqa: E402
app.include_router(run_progress_router)

# --- LLM Lab (self-contained sibling package) --------------------------------
# All of the Lab's subprocess (llama-server) + file-write (transcripts) code lives under
# llm_lab/, a SIBLING of the self-checked observatory/ package (same arrangement as crew/).
# app.py only imports + mounts the router here — a plain import + include_router, no forbidden
# tokens — so the startup read-only self-check stays green. Wrapped so a Lab import problem
# can never abort the read-only observer.
try:
    from llm_lab.router import lab_router
    app.include_router(lab_router)
    log.info("LLM Lab router mounted (/lab + /api/lab/*)")
except Exception as exc:  # never let a Lab import issue abort startup
    log.warning("LLM Lab router NOT mounted (%s)", exc)


@app.middleware("http")
async def _no_stale_static(request: Request, call_next):
    """Cache policy for /static assets, balancing redeploy-freshness against the
    page-switch flash.

    The asset URLs already carry a ``?v=<mtime>`` cache-bust token, so a versioned
    request can be cached *immutably*: the token changes whenever the file changes,
    which itself busts the cache after a redeploy. Caching it long-lived lets the
    browser reuse the already-parsed stylesheet on every navigation, so the new page
    paints styled on the first frame — no flash of the unstyled (white background +
    default blue links) document while a revalidation round-trip completes.

    An un-versioned /static request (no ``?v=``) keeps ``no-cache`` as a safety net so
    a redeploy never serves a stale JS/CSS (e.g. a cached old app.js with no
    startLive() => a blank Live page)."""
    response = await call_next(request)
    try:
        if request.url.path.startswith("/static/"):
            if "v=" in (request.url.query or ""):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache, must-revalidate"
    except Exception:
        pass
    return response


@app.get("/api/asset_v")
async def api_asset_v():
    """The current frontend build token — the UPDATE BEACON's server side.

    Long-lived pages (/talk, /live) stamp the token they were rendered with on <body
    data-asset-v> and poll this; a mismatch means the frontend changed under an open tab
    (the 2026-07-12 lesson: a pre-deploy /talk tab silently ran last week's voice.js).
    The page then offers a reload banner — never a forced reload."""
    return {"ok": True, "v": _asset_v()}


# The workflow-unit routes' `_find_unit` helper moved to api/workflows.py, the page
# routes (/, /live_pty, /gallery, /gcg-gallery, /talk, /closed, /settings, the /plan
# tombstone) to api/pages.py, and the GCG avatar-head catalog (/api/gcg-gallery/*,
# /api/talk/heads, /head_animator/{path}) to api/gcg_gallery.py — A8 architecture
# refactor. app.py mounts the routers above and re-exports their helpers.


# The Holy Center routes (persona + lanes + the /talk tool-loop chat) moved to
# api/holy.py (A5 architecture refactor); app.py mounts holy_router above and
# re-exports `_holy` from it.


@app.get("/api/settings")
async def api_settings_get():
    try:
        from operator_settings import store as _operator_settings
        _operator_settings.apply_to_config(config)
        return _operator_settings.snapshot()
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/settings")
async def api_settings_post(request: Request):
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    if body is not None and not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "settings body must be an object"}, status_code=400)
    try:
        from operator_settings import store as _operator_settings
        body = dict(body or {})
        loop_block = body.pop("loop_engine", None)
        # HologramChat speech: one browser's legacy localStorage values, imported ONCE by web
        # Settings (it clears them after) — migration input only, never a second authority.
        legacy_block = body.pop("holo_legacy_import", None)
        if legacy_block is not None:
            if not isinstance(legacy_block, dict) or legacy_block.get("source") != "browser":
                raise ValueError('holo_legacy_import must be {"source": "browser", "values": {…}}')
        spawn_peek = body.get("spawn_command")
        rest = {k: v for k, v in body.items() if k != "spawn_command"}
        if rest:
            # Validate the main block FIRST: a request that will 400 must write nothing — it used
            # to save its loop_engine part and then fail on the rest.
            await asyncio.to_thread(_operator_settings.save, rest, dry_run=True)
        if spawn_peek is not None and not isinstance(spawn_peek, dict):
            raise ValueError("spawn_command must be an object")
        if loop_block is not None:
            if not isinstance(loop_block, dict):
                raise ValueError("loop_engine must be an object")
            revision = loop_block.get("revision")
            if not isinstance(revision, int) or isinstance(revision, bool):
                raise ValueError("loop_engine.revision must be an integer")
            await asyncio.to_thread(
                _operator_settings.save_loop_engine, dict(loop_block), revision
            )
        legacy_record = None
        if legacy_block is not None:
            legacy_record = await asyncio.to_thread(
                _operator_settings.import_browser_holo_voice, legacy_block.get("values"))
        spawn_block = body.pop("spawn_command", None)
        if spawn_block is not None:
            # Settings → Agent spawn commands: ONE row per POST — {kind, name, command} to set
            # an override, {kind, name, reset: true} to clear it. Validation lives in the store
            # (a bad command raises ValueError → 400 and writes NOTHING, keeping the old value).
            if not isinstance(spawn_block, dict):
                raise ValueError("spawn_command must be an object")
            if spawn_block.get("reset"):
                await asyncio.to_thread(
                    _operator_settings.reset_spawn_command,
                    spawn_block.get("kind"), spawn_block.get("name"))
            else:
                await asyncio.to_thread(
                    _operator_settings.save_spawn_command,
                    spawn_block.get("kind"), spawn_block.get("name"),
                    spawn_block.get("command"))
        if body:
            data = await asyncio.to_thread(_operator_settings.save, body)
        else:
            data = await asyncio.to_thread(_operator_settings.snapshot)
        _operator_settings.apply_to_config(config)
        if legacy_record is not None:
            data = dict(data, holo_legacy_import=legacy_record)
        return JSONResponse(data, status_code=200)
    except ValueError as exc:
        from operator_settings.store import LoopEngineRevisionConflict
        status = 409 if isinstance(exc, LoopEngineRevisionConflict) else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/settings failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


def _loop_engine_cli_behaviour() -> list:
    """Per-CLI send behaviour for the Settings readout (best-effort — never fails the settings GET)."""
    try:
        from observatory import config as _config
        from loop_engine import cli_quirks as _quirks
        shells = set(getattr(_config, "_SHELL_ARGV", {}) or {})
        kinds = [k for k in getattr(_config, "AGENT_ARGV", {}) if k not in shells]
        return _quirks.describe(kinds)
    except Exception as exc:  # noqa: BLE001 — a missing quirk table must not blank the settings page
        log.warning("loop_engine cli behaviour table unavailable (%s)", exc)
        return []


@app.get("/api/loop_engine")
async def api_loop_engine_get():
    """Current loop-engine settings plus the effective watched live panes."""
    def _build():
        from operator_settings import store as _operator_settings
        block = _operator_settings.effective_loop_engine()
        cfg = loop_engine_settings.load_config()
        panes = gather_panes()
        return {
            "enabled": cfg.enabled,
            "auto_enroll": cfg.auto_enroll,
            "auto_enroll_owned": cfg.auto_enroll_owned,
            "continue_word": cfg.continue_word,
            "allowed_words": list(cfg.allowed_words),
            "enrolled": sorted(cfg.enrolled_panes),
            "excluded": sorted(cfg.excluded_panes),
            "revision": int(block.get("revision", 0)),
            "watched": loop_engine_enrollment.watched_ids(panes, cfg),
            # HOW the engine delivers, per wired CLI. The kind list is derived from the spawn-button
            # table (config.AGENT_ARGV minus shells/editors, same as /api/gallery) and each row is
            # answered by loop_engine.cli_quirks' own predicates — so a newly wired CLI or a newly
            # added quirk shows up in Settings with no second edit and the readout cannot drift from
            # what the engine actually does to the pane.
            "cli_behaviour": _loop_engine_cli_behaviour(),
        }
    try:
        return JSONResponse(await asyncio.to_thread(_build))
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/loop_engine GET failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/loop_engine/pane/{pane_id}")
async def api_loop_engine_pane_toggle(pane_id: str, request: Request):
    """Toggle one live pane's keep-alive enrollment using the loop_engine CAS revision."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)

    def _toggle():
        from operator_settings import store as _operator_settings
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        keep_alive = body.get("keep_alive")
        if not isinstance(keep_alive, bool):
            raise ValueError("keep_alive must be a boolean")
        revision = body.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            raise ValueError("revision must be an integer")

        panes = gather_panes()
        live_ids = {p.pane_id for p in panes}
        if pane_id not in live_ids:
            raise ValueError(f"pane_id {pane_id!r} is not currently live")

        block = _operator_settings.effective_loop_engine()
        cfg = loop_engine_settings.load_config()
        new_block = dict(block)
        snapshot = next((p for p in panes if p.pane_id == pane_id), None)
        owned = snapshot is not None and loop_engine_enrollment.is_owned(snapshot)
        if cfg.auto_enroll and owned and not cfg.auto_enroll_owned:
            # OWNED pane (a crew/train run drives it) — auto-enroll deliberately skips it, so
            # clearing excluded_panes would change nothing and the operator's ✓ would silently
            # not stick. The only thing that can enrol an owned pane is the EXPLICIT override,
            # which is exactly what this toggle is, so write enrolled_panes even in auto mode.
            enrolled = set(cfg.enrolled_panes)
            excluded = set(cfg.excluded_panes)
            if keep_alive:
                enrolled.add(pane_id)
                excluded.discard(pane_id)      # an explicit ✓ beats a stale exclusion
            else:
                enrolled.discard(pane_id)      # drop the override; ownership excludes it again
            new_block["enrolled_panes"] = sorted(enrolled)
            new_block["excluded_panes"] = sorted(excluded)
        elif cfg.auto_enroll:
            excluded = set(cfg.excluded_panes)
            enrolled = set(cfg.enrolled_panes)
            if keep_alive:
                excluded.discard(pane_id)
            else:
                excluded.add(pane_id)
                # is_keep_alive() answers True for an EXPLICIT enrolment before it ever reads
                # excluded_panes — so an enrolment left over from auto-enroll-off mode would
                # make this untick a silent no-op. Drop it so both lists agree with the answer.
                enrolled.discard(pane_id)
            new_block["excluded_panes"] = sorted(excluded)
            new_block["enrolled_panes"] = sorted(enrolled)
        else:
            enrolled = set(cfg.enrolled_panes)
            if keep_alive:
                enrolled.add(pane_id)
            else:
                enrolled.discard(pane_id)
            new_block["enrolled_panes"] = sorted(enrolled)

        saved = _operator_settings.save_loop_engine(new_block, revision)
        return {"revision": saved["revision"], "keep_alive": keep_alive}

    try:
        return JSONResponse(await asyncio.to_thread(_toggle))
    except Exception as exc:  # noqa: BLE001
        from operator_settings.store import LoopEngineRevisionConflict
        status = 409 if isinstance(exc, LoopEngineRevisionConflict) else 400
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=status)


@app.get("/api/loop_engine/rules")
async def api_loop_engine_rules_get():
    """The DEFINED rule list for the Settings section, read from the three rule files.

    The files stay the source of truth; this is a projection of them, not a separate store.
    """
    def _build():
        from loop_engine import rules_editor
        return rules_editor.list_rules()
    try:
        return JSONResponse(await asyncio.to_thread(_build))
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/loop_engine/rules GET failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@app.post("/api/loop_engine/rules")
async def api_loop_engine_rules_post(request: Request):
    """Apply one operator edit to a rule: add / edit / remove a pattern, or enable / disable it.

    The edit is validated (regex compiles, action still allowlisted, rule keeps >= 1 pattern and
    still parses), written back to its .md file with all comments preserved, and revision-bumped.
    The running supervisor picks it up on its next tick via RulesetHolder — no restart.

    The send-word allowlist is NOT reachable from here; it stays in operator_settings.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)

    def _apply():
        from loop_engine import rules_editor
        if not isinstance(body, dict):
            raise rules_editor.RulesEditError("request body must be a JSON object")
        op = str(body.get("op") or "").strip()
        bucket = str(body.get("bucket") or "").strip()
        rule = str(body.get("rule") or "").strip()
        if not rule:
            raise rules_editor.RulesEditError("rule is required")
        if op == "add_pattern":
            return rules_editor.add_pattern(bucket, rule, body.get("pattern") or "")
        if op == "edit_pattern":
            return rules_editor.edit_pattern(bucket, rule, _int(body.get("index")),
                                             body.get("pattern") or "")
        if op == "remove_pattern":
            return rules_editor.remove_pattern(bucket, rule, _int(body.get("index")))
        if op == "set_enabled":
            enabled = body.get("enabled")
            if not isinstance(enabled, bool):
                raise rules_editor.RulesEditError("enabled must be a boolean")
            return rules_editor.set_enabled(bucket, rule, enabled)
        raise rules_editor.RulesEditError(f"unknown op {op!r}")

    def _int(value):
        from loop_engine import rules_editor
        if not isinstance(value, int) or isinstance(value, bool):
            raise rules_editor.RulesEditError("index must be an integer")
        return value

    try:
        return JSONResponse(await asyncio.to_thread(_apply))
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/loop_engine/rules POST failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


# ---------------------------------------------------------------------------
# The live-pane routes (JSON API, all read-only) moved to api/pane_live.py, and the
# pane ACTION routes (send/stop/close/spawn) to api/pane_actions.py — A11 architecture
# refactor. app.py mounts both routers above and re-exports their helpers.
# ---------------------------------------------------------------------------








# The local image picker (/api/fs/list + /api/fs/image) moved to api/fs.py, and the
# Research page (/research + /api/research/*) to api/research.py (A7 architecture
# refactor); app.py mounts fs_router + research_router above and re-exports `_HOME`,
# `_IMAGE_EXTS`, `_safe_dir`, `_REPO_ROOT`, `_RESEARCH_ROOTS` and the `_research_*`
# helpers from them. A test patching the roots must patch the MODULE that owns them
# (api.fs / api.research) — a patch on the re-export here would not reach the handlers.


# The Crew Train (/train page + /api/train/* + 🗄 Train History) moved to
# api/train.py (A6 architecture refactor); app.py mounts train_router above and
# re-exports `_train_body`, `_train_delegate` and `_train_prompts_state` from it.








# The ⟳ self-restart control (POST /api/ui/restart + its fork/exec helper) moved to
# api/system.py (A6 architecture refactor); app.py mounts system_router above and
# re-exports `_RESTART_SCRIPT` + `_fork_restart_observatory` from it.


# The workflow-unit routes (/api/workflows + /api/workflows/{unit_id}) moved to
# api/workflows.py and the two WebSockets (/ws board deltas + /ws/{sid} terminal relay)
# to api/ws.py — A8 architecture refactor; app.py mounts both routers above and
# re-exports `_find_unit`.


# ---------------------------------------------------------------------------
# Health (cheap, read-only) — also used by the footer health strip.
# ---------------------------------------------------------------------------
@app.get("/api/health")
async def api_health():
    try:
        units = _board.units.values()
        pairs = sum(1 for u in units if getattr(u, "kind", None) == "pair")
        workflows = sum(1 for u in units if getattr(u, "kind", None) == "workflow")
        try:
            live_panes = len(await asyncio.to_thread(holo_terminal.list_panes))   # blocking ptyd call
        except Exception as exc:
            log.warning("health pane count failed (%s)", exc)
            live_panes = 0
        return JSONResponse(
            {
                "ok": True,
                "generated_at": _board.generated_at,
                "now": _iso_now(),
                "pairs": pairs,
                "workflows": workflows,
                "live_panes": live_panes,
                "ws_clients": len(_board.clients),
                "poll_s": config.HOLO_TERMINAL_POLL_S,
            }
        )
    except Exception as exc:
        log.warning("/api/health failed (%s)", exc)
        return JSONResponse({"ok": False})


# The voice-in readiness probe (/api/voice/status) moved to api/voice.py (A7
# architecture refactor); app.py mounts voice_router above.
