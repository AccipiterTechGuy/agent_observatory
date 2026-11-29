"""api.train — the Crew Train: the /train board's page + its whole HTTP surface.

Moved verbatim out of ``app.py`` (A6, architecture refactor), which re-exports
``_train_body``, ``_train_delegate`` and ``_train_prompts_state`` so those names stay
reachable under their original ``app.<name>`` spelling. Mount with::

    from api.train import train_router
    app.include_router(train_router)

One purpose-named category, in three groups, in the app.py order (unchanged):
the board (page + state + calibration/maiden flags), the operator settings surface
(train settings toggles, agent_config role defaults, per-agent calibration, the
editable role-briefing prompts), the card CRUD + ⏹ STOP, and 🗄 Train History.

EVERY handler here VALIDATES + DELEGATES: the filesystem mutation lives in the
``train_store`` / ``conveyor_engine`` siblings, which the read-only startup self-check
never scans. That separation is what keeps this module green now that the self-check
DOES scan ``api/`` (A1) — a write moved up into a route here would refuse startup.
The lazy ``import train_store`` / ``from conveyor_engine import ...`` inside the handlers
is preserved exactly as it was in app.py: a store/engine import problem must never abort
startup of the read-only observer.

App-local state comes from ``runtime.state`` (A3): ``templates``/``_asset_v`` for the
page render. Those are the SAME objects app.py re-exports, so a test patching
``app.templates`` and a handler here still see one object.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from runtime.state import _asset_v, templates

log = logging.getLogger("agent_observatory")

train_router = APIRouter()


# ---------------------------------------------------------------------------
# Crew Train (/train) — phase T1: the spec-conveyor board (UI PERSISTENCE ONLY).
#
# A TODO board where spec cards ride a conveyor into crews one by one. T1 builds
# the PAGE ONLY: it wires NOTHING — no crewctl, no pane send, no polling, no
# timers. These routes only persist cards (create / edit / drag between columns)
# and read the launch-sequence config. Every handler VALIDATES + delegates to the
# ``train_store`` sibling (never scanned by the read-only self-check, exactly like
# ``research_store``/``gallery_store``) — NONE performs a filesystem mutation
# itself. The board is a SHARED surface by design (human drags cards; later phases'
# ``trainctl`` touches the SAME store). See agent_observatory/docs/archive/CREW_TRAIN_PLAN.md.
# ---------------------------------------------------------------------------
@train_router.get("/train", response_class=HTMLResponse)
async def train_page(request: Request):
    """Crew Train board (T1): 5 columns, drag-and-drop spec cards, no crew wiring."""
    try:
        return templates.TemplateResponse(
            request, "train.html", {"asset_v": _asset_v()},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("train page render failed (%s)", exc)
        return HTMLResponse(
            "<h1>agent observatory</h1><p>Crew Train template unavailable</p>",
            status_code=200,
        )


def _current_role(run: dict | None) -> str:
    """The role a run is on NOW: the newest pane it opened that is not closed yet.

    run.json ``panes`` gains its roles in departure order (CO, then AU, then SU), so the last
    still-open key is the step the run has reached. "" when there is no run or no open pane.

    A second coder's seat (``CO2``, spawned lazily after a coder switch — so it lands LAST in the
    map) is the CO STEP, not a step of its own: it never counts as "furthest reached", and a CO2
    that is the only open pane reads as ``CO``. The steps pipe therefore never sticks on CO2.
    """
    if not isinstance(run, dict):
        return ""
    panes = run.get("panes") if isinstance(run.get("panes"), dict) else {}
    closed = run.get("panes_closed") if isinstance(run.get("panes_closed"), dict) else {}
    open_roles = [r for r in panes if r not in closed]
    steps = [r for r in open_roles if r != "CO2"]
    if steps:
        return steps[-1]
    return "CO" if open_roles else ""


def _stamp_current_roles(cards: list) -> None:
    """Add ``current_role`` (CO/AU/SU or "") to every IN PROGRESS card, read from its run.json —
    the rail yard lights that step on the running train. Read-only."""
    from conveyor_engine import runs as _runs
    for c in cards:
        if c.get("status") == "in_progress" and c.get("crew_id"):
            c["current_role"] = _current_role(_runs.read_run(c["crew_id"]))


def _board_hold():
    """The board-level ``landing_hold`` the ON RAILS strip shows. One lane: today's board-wide
    answer. 2–3 lanes: only a hold that stops EVERY lane (R2 — an observatory restart queued or
    still to come); a landing that holds only its own lane (R3) is in ``lanes_state``."""
    import train_store
    from conveyor_engine import landing as _landing
    lanes = train_store.board_lanes()
    if lanes <= 1:
        return _landing.landing_hold()
    hold = _landing.landing_hold(lane=1, lanes=lanes)
    return hold if hold and hold.get("scope") == "all" else None


def _lane_states(cards: list) -> tuple:
    """🛤 Per-lane run state for ``/api/train/state``: ``[{lane, running_card, held, run_id,
    departing, waiting, landing_hold}]`` for every lane of the board, plus the queued observatory
    restart (``None`` when none). Read-only.

    HOLD: a lane whose run waits for an ``OPERATOR RULING`` has its ⛔ card as ``running_card``
    with ``held: true`` — the run is alive (driver, lock, panes), so the lane is NOT idle and an
    observatory restart must wait for it exactly as for any running card."""
    import train_store
    from conveyor_engine import landing as _landing, restart_queue, runlock
    from conveyor_engine import status as _tstatus
    lanes = train_store.board_lanes()
    locks = runlock.live_locks()
    out = []
    for n in range(1, lanes + 1):
        running = next((c for c in cards if c.get("status") == "in_progress"
                        and train_store.card_lane(c, lanes) == n), None)
        held = None
        if running is None:
            held = next((c for c in cards if train_store.card_lane(c, lanes) == n
                         and _tstatus.card_held(c)), None)
            running = held
        lock = locks.get(n)
        hold = _landing.landing_hold(lane=n, lanes=lanes)
        out.append({
            "lane": n,
            "running_card": running.get("slug") if running else None,
            "held": held is not None,
            "run_id": (running.get("crew_id") if running else None) or (lock or {}).get("run_id"),
            "departing": bool(lock) and running is None,
            "waiting": sum(1 for c in cards if c.get("status") == "on_rails"
                           and train_store.card_lane(c, lanes) == n),
            "landing_hold": ({**hold, "line": _landing.hold_line(hold)} if hold else None),
        })
    return out, restart_queue.read_pending()


@train_router.get("/api/train/state")
async def api_train_state():
    """Full board state: cards (sorted), board flags, the launch-sequence config, the current
    departure ``calibration_error`` (``None`` when clear — the /train page shows/hides its window
    on it), and the DEPARTURE GATE's ``landing_hold`` (``None`` when the rails are open).

    ``landing_hold`` is the LOUD board state of :mod:`conveyor_engine.landing`: while a shipped
    run is still LANDING (its supervisor is merging/pushing and about to deploy-restart this very
    observatory), the next queued card does NOT depart — and the 🚉 ON RAILS column says so with
    the holding run's id instead of leaving the operator to wonder why nothing left."""
    try:
        from train_store import describe
        from conveyor_engine import settings as _train_settings
        data = await asyncio.to_thread(describe)
        # the number a card with no "switch after" of its own follows (the loadout card shows it)
        data["coder_switch_after"] = await asyncio.to_thread(_train_settings.coder_switch_after)
        try:
            from conveyor_engine import panel_error_antigravity as panel_error
            data["calibration_error"] = await asyncio.to_thread(panel_error.read)
        except Exception:  # noqa: BLE001 — a convenience field, never break the board
            data["calibration_error"] = None
        try:
            from conveyor_engine import landing as _landing
            hold = await asyncio.to_thread(_board_hold)
            data["landing_hold"] = ({**hold, "line": _landing.hold_line(hold)} if hold else None)
        except Exception:  # noqa: BLE001 — a convenience field, never break the board
            data["landing_hold"] = None
        try:
            await asyncio.to_thread(_stamp_current_roles, data.get("cards") or [])
        except Exception:  # noqa: BLE001 — a convenience field, never break the board
            pass
        try:
            lanes_state, pending = await asyncio.to_thread(_lane_states, data.get("cards") or [])
            data["lanes_state"] = lanes_state
            data["restart_pending"] = pending
        except Exception:  # noqa: BLE001 — a convenience field, never break the board
            data["lanes_state"] = []
            data["restart_pending"] = None
        return JSONResponse(data)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/state failed (%s)", exc)
        return JSONResponse(
            {"ok": False, "error": str(exc), "cards": [], "board": {},
             "agent_config": {}}, status_code=500)


@train_router.post("/api/train/calibration/clear")
async def api_train_calibration_clear(request: Request):
    """Dismiss the current departure calibration error (the /train error window's ✕) — every
    lane's slot, or one lane's with ``{"lane": N}``."""
    lane = None
    try:
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("lane"), int) and not isinstance(body.get("lane"), bool):
            lane = body["lane"]
    except Exception:  # noqa: BLE001 — no/garbage body = clear every slot (the old call shape)
        pass
    try:
        from conveyor_engine import panel_error_antigravity as panel_error
        await asyncio.to_thread(panel_error.clear, lane)
        return JSONResponse({"ok": True})
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/calibration/clear failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@train_router.post("/api/train/unstick")
async def api_train_unstick():
    """Free a board frozen by a run whose DRIVER DIED mid-flight — the ⟳ Restart obs button's
    first move (see /train). Request-scoped, operator-triggered ONLY; nothing calls it on a loop.

    A restart/kill leaves an in-flight run's run.json ACTIVE (``running``/``departing``) with its
    panes still alive, and :func:`conveyor_engine.landing.landing_hold` reads that as an infinite,
    ceiling-less hold — so the next card never departs (the 2026-07-21 stuck board). Two moves,
    both provably safe on a HEALTHY board because both key off the run lock's liveness:

      * clear a STALE departure-lock file (its holder pid is gone) — :func:`runlock.clear_if_stale`;
      * orphan every ACTIVE run that NO LIVE driver still holds — a genuinely-driven run holds
        ``.active.json`` with a live pid, so it is excluded by run id and never touched.

    Returns the run ids it orphaned + whether a stale lock was cleared, so the caller can say what
    it did. The panes are left OPEN (readable); the following obs restart is what the button pairs
    this with.

    Also reconciles crew GHOSTS in the same request (train card: crew GHOST-RECONCILE nro 2a): a
    crew whose engine died mid-run without writing a terminal status is stuck LIVE forever unless
    checked against ptyd ground truth, and the operator pressing this button is exactly the moment
    to check — no need to wait for the restart that follows it. Keyed off the SAME liveness proof
    as the run-lock unstick above (ptyd is ground truth, not obs's own state), and best-effort: a
    crew-side hiccup here must never fail the run-lock unstick this button exists for."""
    try:
        from conveyor_engine import runlock, runs

        def _unstick():
            # every lane's genuinely live driver (a lane lock with a live pid)
            live_runs = {str(lk.get("run_id") or "") for lk in runlock.live_locks().values()}
            live_run = ",".join(sorted(r for r in live_runs if r))
            lock_cleared = runlock.clear_if_stale()        # every lane's stale lock file
            orphaned = []
            held_ended = []
            for run_id in runs.list_run_ids():
                if run_id in live_runs:
                    continue                               # a live driver holds this — leave it
                try:
                    if runs.mark_orphaned(run_id):
                        orphaned.append(run_id)
                    elif runs.end_dead_hold(run_id):       # HELD with no driver → blocked (resumable)
                        held_ended.append(run_id)
                except Exception:  # noqa: BLE001 — one bad run must not stop the unstick
                    log.exception("/api/train/unstick: could not orphan %s", run_id)
            crew_ghosts = 0
            try:
                from crew import manifest as _crew_manifest
                from observatory import ptyd_client
                sessions = ptyd_client.list_sessions_checked()
                live_ids = {s["id"] for s in sessions} if sessions is not None else None
                _, crew_ghosts = _crew_manifest.rebuild_live_index(live_pane_ids=live_ids)
            except Exception:  # noqa: BLE001 — crew reconcile is best-effort, never fails unstick
                log.exception("/api/train/unstick: crew ghost-reconcile failed")
            return {"lock_cleared": lock_cleared, "orphaned": orphaned,
                    "held_ended": held_ended,
                    "live_run": live_run, "crew_ghosts_reconciled": crew_ghosts}

        result = await asyncio.to_thread(_unstick)
        return JSONResponse({"ok": True, **result})
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/unstick failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@train_router.post("/api/train/maiden_played")
async def api_train_maiden_played():
    """Mark the maiden-departure banner video as played — ONCE EVER, server-enforced.

    Idempotent: a second POST just re-confirms the already-True flag (no error, no replay).
    ``static/train.js`` calls this right after ``TrainBanner.playMaiden()`` the first time a
    poll shows any card ``in_progress`` while the flag is still unset.
    """
    try:
        import train_store as tstore
        board = await asyncio.to_thread(tstore.set_maiden_departure_played, True)
        return JSONResponse({"ok": True, "board": board})
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/maiden_played failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@train_router.get("/api/train/settings")
async def api_train_settings_get():
    """The T3 AUTO-FEED + T5 Merge/Push toggles' current state, for the Settings § Crew Train
    defaults page."""
    try:
        from conveyor_engine import settings as _train_settings

        def _read():
            return {
                "autofeed": _train_settings.autofeed_enabled(),
                "merge_on_pass": _train_settings.merge_on_pass_enabled(),
                "push_on_merge": _train_settings.push_on_merge_enabled(),
                "autoclose_panes": _train_settings.autoclose_panes_enabled(),
                "autoclose_delay_minutes": _train_settings.autoclose_delay_minutes(),
                "coder_switch_after": _train_settings.coder_switch_after(),
            }
        state = await asyncio.to_thread(_read)
        return JSONResponse({"ok": True, **state})
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/settings failed (%s)", exc)
        # Fail-safe payload — this branch runs when the settings module itself is unreachable,
        # so it cannot ask it for its own default (15 = settings.AUTOCLOSE_DELAY_DEFAULT_MIN).
        return JSONResponse({"ok": False, "error": str(exc), "autofeed": False,
                             "merge_on_pass": False, "push_on_merge": False,
                             "autoclose_panes": False, "autoclose_delay_minutes": 15,
                             "coder_switch_after": 2},
                            status_code=500)


@train_router.post("/api/train/settings")
async def api_train_settings_save(request: Request):
    """Save any of the T3/T5 toggles — ``{"autofeed": bool}`` and/or ``{"merge_on_pass": bool}``
    and/or ``{"push_on_merge": bool}``. Default-OFF arming philosophy: this is the ONLY path
    that can turn any of them on (no auto-arm from any other action)."""
    body, err = await _train_body(request)
    if err:
        return err
    keys = ("autofeed", "merge_on_pass", "push_on_merge", "autoclose_panes",
            "autoclose_delay_minutes", "coder_switch_after")
    if not any(k in body for k in keys):
        return JSONResponse({"ok": False, "error": "body must include one of "
                             "'autofeed'/'merge_on_pass'/'push_on_merge'/'autoclose_panes'/"
                             "'autoclose_delay_minutes'/'coder_switch_after'"},
                            status_code=400)
    for numeric in ("autoclose_delay_minutes", "coder_switch_after"):
        if numeric not in body:
            continue
        # A NUMBER, not a flag: reject garbage loudly rather than silently storing the default —
        # the operator typed something, and a wrong delay is a pane closed at the wrong time.
        raw = body.get(numeric)
        if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
            return JSONResponse({"ok": False, "error": f"{numeric} must be a number"},
                                status_code=400)
        try:
            float(raw)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": f"{numeric} must be a number"},
                                status_code=400)

    def _run():
        from conveyor_engine import settings as _train_settings
        result = {}
        if "autofeed" in body:
            result["autofeed"] = _train_settings.set_autofeed_enabled(bool(body.get("autofeed")))
        if "merge_on_pass" in body:
            result["merge_on_pass"] = _train_settings.set_merge_on_pass_enabled(
                bool(body.get("merge_on_pass")))
        if "push_on_merge" in body:
            result["push_on_merge"] = _train_settings.set_push_on_merge_enabled(
                bool(body.get("push_on_merge")))
        if "autoclose_panes" in body:
            result["autoclose_panes"] = _train_settings.set_autoclose_panes_enabled(
                bool(body.get("autoclose_panes")))
        if "autoclose_delay_minutes" in body:
            # The setter CLAMPS to [0, 1440] and returns what it actually stored, so the UI
            # snaps to the real value instead of showing a delay that isn't in force.
            result["autoclose_delay_minutes"] = _train_settings.set_autoclose_delay_minutes(
                body.get("autoclose_delay_minutes"))
        if "coder_switch_after" in body:
            result["coder_switch_after"] = _train_settings.set_coder_switch_after(
                body.get("coder_switch_after"))
        return result

    try:
        saved = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/settings save failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "save failed"}, status_code=500)
    return JSONResponse({"ok": True, **saved})


@train_router.get("/api/train/agent_config")
async def api_train_agent_config():
    """Read-only role-defaults + per-agent switch surface for Settings display."""
    try:
        from train_store import describe_agent_config
        data = await asyncio.to_thread(describe_agent_config)
        return JSONResponse(data)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/agent_config failed (%s)", exc)
        return JSONResponse(
            {"ok": False, "error": str(exc), "role_defaults": {}, "agents": {}},
            status_code=500)


@train_router.post("/api/train/agent_config/favorites")
async def api_train_agent_config_favorites(request: Request):
    """Save ONE agent's FAVOURITE models — the shortlist the model pickers offer.

    Body: ``{"agent": "<name>", "models": ["<id>", …]}``. Empty list = no shortlist, so the pickers
    fall back to the whole probed catalog; that is the DEFAULT and the reason favourites exist at
    all is opencode, whose probe finds 100+ ids of which a handful run without a provider key.
    Display-only by design: validation still reads the full ``models`` list, so a card already
    carrying a non-favourite model stays valid. Returns the fresh ``describe_agent_config`` shape.
    """
    body, err = await _train_body(request)
    if err:
        return err

    def _run():
        import train_store as tstore
        if not isinstance(body, dict):
            return ("bad", "request body must be a JSON object")
        agent = str(body.get("agent") or "").strip()
        models = body.get("models")
        try:
            return ("ok", tstore.write_agent_favorites(agent, models))
        except tstore.InvalidField as exc:
            return ("bad", str(exc))
        except tstore.TrainStoreError as exc:
            return ("bad", str(exc))
        except OSError as exc:
            return ("err", str(exc))

    try:
        kind, payload = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/agent_config/favorites failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if kind == "bad":
        return JSONResponse({"ok": False, "error": payload}, status_code=400)
    if kind == "err":
        return JSONResponse({"ok": False, "error": payload}, status_code=500)
    return JSONResponse(payload, status_code=200)


@train_router.post("/api/train/agent_config/role_defaults")
async def api_train_agent_config_role_defaults(request: Request):
    """Save operator-edited per-role LOADOUT defaults (Settings § Crew Train defaults).

    Body: ``{SU:{agent,model,effort}, CO:{...}, AU:{...}}``. Validates strictly (agent
    must be real & never ``auto``; model/effort must be ``auto`` or a real option for
    the chosen agent — an explicit save REJECTS with 400 rather than silently clamping)
    and atomically rewrites only ``role_defaults`` in ``train/agent_config.json`` —
    ``agents``/``_comment`` survive untouched. Returns the fresh
    ``describe_agent_config`` shape so the page can repaint without a reload.
    """
    body, err = await _train_body(request)
    if err:
        return err

    def _run():
        import train_store as tstore
        try:
            return ("ok", tstore.write_role_defaults(body))
        except tstore.InvalidField as exc:
            return ("bad", str(exc))
        except tstore.TrainStoreError as exc:
            return ("bad", str(exc))
        except OSError as exc:
            return ("err", str(exc))

    try:
        kind, payload = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/agent_config/role_defaults failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if kind == "bad":
        return JSONResponse({"ok": False, "error": payload}, status_code=400)
    if kind == "err":
        return JSONResponse({"ok": False, "error": payload}, status_code=500)
    return JSONResponse(payload, status_code=200)


@train_router.post("/api/train/calibrate/{agent}")
async def api_train_calibrate(agent: str):
    """Calibrate ONE agent's REAL ``/model`` + ``/effort`` switch surface and store it.

    Opens that CLI in a SCRATCH pane (or reads its authoritative catalog for codex/qwen), parses
    the real surface, and writes it into ``train/agent_config.json`` (a parse failure stores
    NOTHING — the old list survives). Guard: an unknown agent is 400. A live train departure is
    NOT a guard: the probe spawns and force-closes only its OWN scratch pane (runs track theirs by
    id), presses Escape in every picker, and the config write is atomic — a role spawned later in
    the run just reads the fresher setup template. Returns the calibration result incl.
    evidence/error (``ok`` false with a reason when the probe/parse could not stick).
    """
    import train_store as tstore
    if agent not in tstore.VALID_AGENTS:
        allowed = "|".join(tstore.VALID_AGENTS)
        return JSONResponse({"ok": False, "error": f"unknown agent {agent!r} — one of {allowed}"},
                            status_code=400)
    def _run():
        from conveyor_engine import calibration
        return calibration.calibrate(agent).to_dict()

    try:
        result = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/calibrate/%s failed (%s)", agent, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(result, status_code=200)


def _train_prompts_state():
    """The /api/train/prompts shape: effective bodies + defaults, from BOTH sources (sync helper)."""
    from conveyor_engine import briefings
    import train_store as tstore
    return {**briefings.effective_role_bodies(),
            "defaults": tstore.read_role_prompt_defaults(),
            "builtin_defaults": briefings.default_role_bodies()}


@train_router.get("/api/train/prompts")
async def api_train_prompts_get():
    """The three editable role-briefing instruction bodies (CO/AU/SU) + two default sources.

    ``co``/``au``/``su`` are the EFFECTIVE bodies the next departure renders (the saved text
    when set, else the built-in default). ``defaults`` carries the read-only operator-seeded
    backup (``train/role_prompts.defaults.json``, missing file ⇒ all-blank) so the boxes can
    offer "Load defaults" — a client-side fill only, never auto-saved. ``builtin_defaults``
    carries the hardcoded built-ins so the boxes can separately offer "reset to default". The
    engine-owned protocol parts (join line, verdict commands, ``PASS|NEEDS_FIX|FAIL``) are
    never part of these bodies.
    """
    try:
        data = await asyncio.to_thread(_train_prompts_state)
        return JSONResponse({"ok": True, **data})
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/prompts failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc), "co": "", "au": "", "su": "",
                             "defaults": {"co": "", "au": "", "su": ""},
                             "builtin_defaults": {}}, status_code=500)


@train_router.post("/api/train/prompts")
async def api_train_prompts_save(request: Request):
    """Save any of the editable role-briefing bodies — partial ``{co?, au?, su?}`` ok.

    Each value must be a string within the size cap (oversize REJECTS with 400 — never
    truncated); blank saves back to "use the built-in default". Persisted atomically to
    ``train/role_prompts.json`` by ``train_store`` (the write surface); returns the fresh
    GET shape so both pages repaint without a reload.
    """
    body, err = await _train_body(request)
    if err:
        return err
    import train_store as tstore
    keys = tstore.ROLE_PROMPT_KEYS
    if not any(k in body for k in keys):
        return JSONResponse({"ok": False, "error": "body must include one of 'co'/'au'/'su'"},
                            status_code=400)

    def _run():
        try:
            tstore.write_role_prompts({k: body[k] for k in keys if k in body})
        except tstore.TrainStoreError as exc:
            return ("bad", str(exc))
        except OSError as exc:
            return ("err", str(exc))
        return ("ok", _train_prompts_state())

    try:
        kind, payload = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/prompts save failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "save failed"}, status_code=500)
    if kind == "bad":
        return JSONResponse({"ok": False, "error": payload}, status_code=400)
    if kind == "err":
        return JSONResponse({"ok": False, "error": payload}, status_code=500)
    return JSONResponse({"ok": True, **payload})


def _refuse_if_departing(slug: str, what: str) -> None:
    """🛤 A card a lane has CLAIMED (its run lock names it — the pre-flight / workspace prep
    before it flips to 🚂) can be neither moved nor deleted: moved onto another lane it would
    depart twice. Called under ``train_store.store_lock()`` so the check and the write are one
    step against the autofeed's claim."""
    import train_store as tstore
    from conveyor_engine import runlock
    lk = runlock.claimed_by(slug)
    if lk:
        raise tstore.InvalidField(
            f"🚉 {slug} is departing on lane {lk.get('lane', 1)} (run {lk.get('run_id')}) — it "
            f"cannot be {what} now; wait for it to reach 🚂 IN PROGRESS, or ⏹ STOP it")


async def _train_delegate(fn):
    """Run a train_store mutation off-thread and map its typed refusals to HTTP.

    The store raises the typed errors; app.py only translates them — this keeps
    EVERY filesystem mutation inside ``train_store`` (the sibling the read-only
    self-check never scans) while the route stays a thin validator. ``fn`` returns
    the stored card (or the delete result) on success."""
    import train_store as tstore

    def _run():
        try:
            return ("ok", fn())
        except tstore.NotFound as exc:
            return ("notfound", str(exc))
        except tstore.InvalidSlug as exc:
            return ("badslug", str(exc))
        except tstore.InvalidField as exc:
            return ("bad", str(exc))
        except tstore.TrainStoreError as exc:
            return ("bad", str(exc))
        except OSError as exc:
            return ("err", str(exc))

    try:
        kind, payload = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train delegate failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    codes = {"notfound": 404, "badslug": 400, "bad": 400, "err": 500}
    if kind in codes:
        return JSONResponse({"ok": False, "error": payload}, status_code=codes[kind])
    return JSONResponse({"ok": True, "card": payload}, status_code=200)


async def _train_body(request: Request):
    """Parse a JSON object body; returns (data, error_response). Never raises."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return None, JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"ok": False, "error": "body must be an object"}, status_code=400)
    return body, None


@train_router.get("/api/train/card/{slug}")
async def api_train_card_get(slug: str):
    """One card's full detail plus its latest run's meta (status/verdict) — the single-
    card read surface ``/api/train/state`` doesn't offer, and what the /talk read tools
    (``get_train_card``) call over loopback. 400 on an unsafe slug, 404 if no such card."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)

    def _do():
        card = tstore.read_card(slug)
        if card is None:
            return None
        import train_history
        try:
            latest_run = train_history.latest_run_for_card(slug)
        except Exception:  # noqa: BLE001 — a run-history lookup must never break the card read
            latest_run = None
        return {"card": card, "latest_run": latest_run}

    try:
        data = await asyncio.to_thread(_do)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/card/%s failed (%s)", slug, exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if data is None:
        return JSONResponse({"ok": False, "error": "card not found"}, status_code=404)
    return JSONResponse({"ok": True, **data})


@train_router.post("/api/train/card")
async def api_train_card_create(request: Request):
    """Mint a new spec card in DESIGNING (title + optional spec/spec_file/roles)."""
    body, err = await _train_body(request)
    if err:
        return err
    title, spec, loadout = body.get("title", ""), body.get("spec", ""), body.get("loadout")
    spec_file = body.get("spec_file", "")

    def _do():
        import train_store as tstore
        return tstore.create_card(title=title, spec=spec, loadout=loadout, spec_file=spec_file)

    return await _train_delegate(_do)


@train_router.post("/api/train/card/{slug}/update")
async def api_train_card_update(slug: str, request: Request):
    """Patch a card's editable fields (title/short_title/spec/spec_file/loadout/track/coder_switch_after/repo_path/sealed/verdict/merge_hash/crew_id)."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)
    body, err = await _train_body(request)
    if err:
        return err
    allowed = {"title", "short_title", "spec", "spec_file", "loadout", "track", "repo_path",
               "coder_switch_after", "sealed", "verdict", "merge_hash", "crew_id"}
    fields = {k: v for k, v in body.items() if k in allowed}

    def _do():
        return tstore.update_card(slug, **fields)

    resp = await _train_delegate(_do)
    # ⚠ advisory loadout warnings (CO2 = AU's agent:model …) ride a loadout edit or a seal at the
    # top level — never a refusal, and absent (the response unchanged) when there are none.
    if resp.status_code == 200 and ("loadout" in fields or fields.get("sealed")):
        try:
            import json as _json
            payload = _json.loads(resp.body)
            warnings = tstore.loadout_warnings((payload.get("card") or {}).get("loadout"))
            if warnings:
                payload["warnings"] = warnings
                return JSONResponse(payload, status_code=200)
        except Exception:  # noqa: BLE001 — the update happened; a warning is a courtesy
            pass
    return resp


@train_router.post("/api/train/card/{slug}/move")
async def api_train_card_move(slug: str, request: Request):
    """Drag a card to a column at a position (status + order index)."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)
    body, err = await _train_body(request)
    if err:
        return err
    status = body.get("status")
    order = body.get("order")
    lane = body.get("lane")
    if lane is not None and (isinstance(lane, bool) or not isinstance(lane, int)):
        return JSONResponse({"ok": False, "error": "lane must be an integer 1..3"}, status_code=400)

    def _do():
        with tstore.store_lock():
            _refuse_if_departing(slug, "moved")
            return tstore.move_card(slug, status=status, order=order, lane=lane)

    resp = await _train_delegate(_do)
    # 🛤 the colour rule may have overridden the requested lane — say so at the top level.
    try:
        import json as _json
        payload = _json.loads(resp.body)
        card = payload.get("card") if isinstance(payload, dict) else None
        if isinstance(card, dict) and card.get("lane_note"):
            payload["note"] = card.pop("lane_note")
            return JSONResponse(payload, status_code=resp.status_code)
    except Exception:  # noqa: BLE001 — the move happened; the note is a courtesy
        pass
    return resp


@train_router.post("/api/train/lanes")
async def api_train_lanes(request: Request):
    """🛤 Set the board's lane count ``{lanes: 1..3}`` — the ON RAILS header's lane lamps and
    ``trainctl lanes N``. Refused above ``train_store.LANES_SUPPORTED``, and refused when LOWERING
    while a lane being removed has a departing or running train (the message names it). Raising
    auto-places waiting cards of other colours onto the empty lanes. Returns
    ``{ok, lanes, previous, moved: [{slug, lane}], note}``."""
    import train_store as tstore
    body, err = await _train_body(request)
    if err:
        return err
    n = body.get("lanes")
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 3:
        return JSONResponse({"ok": False, "error": "lanes must be an integer 1..3"}, status_code=400)
    if n > tstore.LANES_SUPPORTED:
        return JSONResponse({"ok": False, "error": f"the engine runs at most "
                             f"{tstore.LANES_SUPPORTED} lane(s) — {n} is a preview only"},
                            status_code=400)

    def _run():
        from conveyor_engine import runlock, status as _tstatus
        # Read the lane claims and change the count as ONE step under the store lock — the same
        # lock a departure claims its card under — so a card claimed a moment later cannot be
        # redistributed, and a claimed card's colour is pinned to its departure lane.
        with tstore.store_lock():
            locks = runlock.live_locks()
            busy = {lane: f"run {lk.get('run_id')}" for lane, lk in locks.items()}
            claimed = {str(lk.get("card_slug")): lane for lane, lk in locks.items()
                       if lk.get("card_slug")}
            try:
                result = tstore.set_lanes(n, busy=busy, claimed=claimed)
            except tstore.TrainStoreError as exc:
                return ("bad", str(exc))
        _tstatus.write()
        return ("ok", result)

    try:
        kind, payload = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/lanes failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if kind != "ok":
        return JSONResponse({"ok": False, "error": payload}, status_code=409)
    return JSONResponse({"ok": True, **payload})


@train_router.post("/api/train/stop")
async def api_train_stop(request: Request):
    """⏹ STOP the active train run(s): halt the loop, ESC + tell its panes, free the card.

    🛤 ``{"lane": N}`` stops ONLY lane N's train (the ⓘ popover's "⏹ Stop this train"); no lane
    (or no body — the top bar's ⏹ STOP) stops EVERY lane's train. ``{"card": slug}`` STOPS &
    CLEARS that one card's run (the ⛔ card's button, see ``_stop_card``): halts its engine if one
    is alive, else ends the dead run; releases its lane's lock and closes its panes.

    Idempotent operator control (T4-STOP). Steps, in fail-safe order:

      0. **DISARM AUTO-FEED** (``crew_train.autofeed`` → OFF) — FIRST, and whether or not a run
         is live. ⏹ STOP means *stop the train*, not *stop this one run*: with the toggle left
         armed the very next autofeed tick departs the next 🚉 ON RAILS card seconds later, so
         the operator's halt undoes itself and the board looks like it "never stopped". Disarming
         before the marker also closes the race where a tick departs while the stop is landing.
         (Other lanes' running trains are NOT halted by a lane stop — they just depart no new
         card until auto-feed is re-armed.)
      1. Find the live run(s) via the lane run locks (:mod:`conveyor_engine.runlock`). None →
         ``{ok:true, note:"no active run"}`` — never an error (the disarm above still stands).
      2. Write the ``.stop`` marker (carrying the operator verdict) so the loop's
         ``abort_check`` aborts on its next poll and releases the run lock in its ``finally``.
      3. ESC-interrupt each of the run's panes and type the halt line — panes LEFT ALIVE as
         evidence (the human closes them).
      4. Mirror ⛔ BLOCKED onto the card with the operator verdict (by=engine). BLOCKED is
         human-movable, so the operator can now pull the card back to LOADOUT.
      5. FREE THE RUN LOCK for this run id — the stop itself guarantees the rails are open
         again, rather than depending on a loop thread that may be wedged mid-turn and never
         reach its own ``finally`` (staleness can't help: the holder pid is alive).

    The marker + the endpoint both carry the SAME verdict text, so whichever writes the ⛔
    last leaves identical text (no clobber)."""
    lane = None
    card_slug = ""
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("lane") is not None:
            lane = body.get("lane")
            if isinstance(lane, bool) or not isinstance(lane, int) or not 1 <= lane <= 3:
                return JSONResponse({"ok": False, "error": "lane must be an integer 1..3"},
                                    status_code=400)
        if isinstance(body, dict) and body.get("card") is not None:
            card_slug = body.get("card")
            if not isinstance(card_slug, str) or not card_slug.strip():
                return JSONResponse({"ok": False, "error": "card must be a card slug"},
                                    status_code=400)
            card_slug = card_slug.strip()
    except Exception:  # noqa: BLE001 — no/garbage body = stop every lane (the old call shape)
        pass
    if lane is not None and card_slug:
        return JSONResponse({"ok": False, "error": "give a lane or a card, not both"},
                            status_code=400)

    def _stop_one(run_id: str, verdict: str, *, slug: str = "", lane_n: int = 1) -> dict:
        import train_store as tstore
        from conveyor_engine import panes as _panes, runlock, runs as _runs, \
            status as _tstatus, transitions

        # The card to ⛔: the caller's (the lock's card_slug, or the 🚂 card itself) wins. Without
        # one, the run's own card_slug; the status file's active_card is LANE 1's running card, so
        # it may only stand in for a lane-1 run — on another lane it named a LIVE bystander and
        # blocked it (audit 2026-10-02: a lane-2 stop with no run.json yet ⛔'d lane 1's train).
        run_data = None
        try:
            raw_run = _runs.read_run(run_id)
            if isinstance(raw_run, dict):
                run_data = raw_run
        except Exception:  # noqa: BLE001 — an odd run id / corrupt run.json must not fail STOP
            run_data = None
        if not slug and run_data is not None:
            slug = str(run_data.get("card_slug") or "")
        if not slug and lane_n == 1:
            try:
                st_data = _tstatus.read()
                slug = str(st_data.get("active_card") or "") if isinstance(st_data, dict) else ""
            except Exception:  # noqa: BLE001
                slug = ""

        # 1) marker (carries the verdict) → the loop aborts on its next poll + releases the lock.
        _runs.request_stop(run_id, verdict)

        # 2) ESC + halt line to the run's panes (left alive — evidence for the human).
        # Best-effort loadout enrichment is isolated so an unreadable card or corrupt run record
        # can NEVER prevent the safety-critical pane halt.
        stop_card = None
        try:
            card_data = None
            if slug:
                try:
                    raw_card = tstore.read_card(slug)
                    if isinstance(raw_card, dict):
                        card_data = raw_card
                except Exception:  # noqa: BLE001 — unreadable card must not block pane halt
                    card_data = None
            run_roles = (run_data.get("roles")
                         if isinstance(run_data, dict) and isinstance(run_data.get("roles"), dict)
                         else {})
            card_loadout = (card_data.get("loadout")
                            if isinstance(card_data, dict) and isinstance(card_data.get("loadout"), dict)
                            else {})
            stop_card = ({"loadout": {**card_loadout, **run_roles}}
                         if (card_loadout or run_roles) else card_data)
        except Exception:  # noqa: BLE001 — metadata enrichment is strictly optional
            stop_card = None

        touched: list = []
        try:
            def _stop_audit(line: str) -> None:
                try:
                    if _runs.log_path(run_id).parent.is_dir():
                        _runs.append_log(run_id, "conveyor", "system", line)
                except Exception:  # noqa: BLE001 — audit log hiccup must not fail the STOP
                    pass

            touched = _panes.stop_run_panes(
                _runs.get_panes(run_id), _panes.LiveTransport(),
                audit=_stop_audit, card=stop_card)
        except Exception as exc:  # noqa: BLE001 — a pane hiccup must not fail the STOP
            log.warning("/api/train/stop pane halt failed (%s)", exc)

        # 3) mirror ⛔ onto the card (engine-owned move) so the human can pull it back.
        card = None
        if slug:
            st = (tstore.read_card(slug) or {}).get("status")
            try:
                if st == "in_progress":
                    card = transitions.block(slug, verdict)      # 🚂 → ⛔ (by engine)
                elif st == "blocked":
                    card = tstore.update_card(slug, verdict=verdict)  # loop won the race — refresh
                else:
                    card = tstore.read_card(slug)
            except Exception as exc:  # noqa: BLE001 — the halt already landed; report the card as-is
                log.warning("/api/train/stop card block failed for %s (%s)", slug, exc)
                card = tstore.read_card(slug)
        # 4) FREE THE RAILS — drop this run's lock ourselves instead of trusting the loop's
        #    `finally` to do it. A stopped run's loop thread can be wedged mid-turn and never
        #    reach that finally, and staleness cannot reclaim the lock either (its holder pid is
        #    very much alive — it IS this observatory). The lock then blocks every future
        #    departure: re-arm auto-feed and nothing moves. Done LAST, so the card is already
        #    terminal before the rails re-open. Scoped by run id — never a bystander's lock.
        lock_freed = runlock.force_release(run_id)
        return {"run_id": run_id, "card": card, "panes": len(touched), "lock_freed": lock_freed}

    def _stop_card(slug: str) -> dict:
        """⏹ STOP & CLEAR one card's run — the ⛔ BLOCKED card's button (and any 🚂 card).

        A ⛔ card is usually a run that has ENDED (an operator stop, a terminal block, the startup
        orphan sweep) — but a coder BLOCKER shows ⛔ while its run is ALIVE, paused for the SU's
        ruling. So:

        * a live lock naming the card's run → a real STOP: halt that engine (marker + ESC +
          verdict), disarm AUTO-FEED, free its lane's lock;
        * a 🚂 card whose engine is gone → the same, with "(its engine was already gone)";
        * a ⛔ card whose run already ended → a TIDY-UP only: its block reason is KEPT (no marker,
          no ESC, no verdict rewrite), AUTO-FEED is left alone, its stale lock is dropped.

        Every case ends the run (``orphaned`` if it still read active), CLOSES its panes now, and
        leaves a ``.clear`` marker so a pane recorded after this (a judge still booting) is closed
        when the engine exits. Refused unless the run belongs to THIS card — the lock's and
        run.json's ``card_slug`` must name it (a hand-edited crew_id must never halt another
        card's train) — and unless the crew id names a real run."""
        import train_store as tstore
        from conveyor_engine import panes as _panes, runlock, runs as _runs, settings as _settings
        from conveyor_engine import status as _tstatus

        c = tstore.read_card(slug)
        if not c:
            return {"ok": False, "error": f"no card {slug!r}", "stopped": []}
        st = c.get("status")
        rid = str(c.get("crew_id") or "")
        if st not in ("in_progress", "blocked") or not rid:
            return {"ok": True, "card": None, "stopped": [], "autofeed": _settings.autofeed_enabled(),
                    "note": f"{slug} is {st} with no run to stop"}
        run = None
        if _runs._RUN_ID_RE.match(rid):
            try:
                run = _runs.read_run(rid)
            except Exception:  # noqa: BLE001
                run = None
        if run is None:
            return {"ok": False, "stopped": [],
                    "error": f"{slug}'s crew id {rid!r} names no run — nothing to stop"}
        if str(run.get("card_slug") or slug) != slug:
            return {"ok": False, "stopped": [],
                    "error": f"run {rid} belongs to {run.get('card_slug')!r}, not {slug!r} — refused"}
        locks = runlock.live_locks()
        holder = next((n for n, lk in locks.items() if str(lk.get("run_id")) == rid), None)
        if holder is not None and str(locks[holder].get("card_slug") or slug) != slug:
            return {"ok": False, "stopped": [],
                    "error": f"lane {holder}'s lock for run {rid} names "
                             f"{locks[holder].get('card_slug')!r}, not {slug!r} — refused"}
        lane_n = holder or _runs.run_lane(run)
        ts = _dt_now()
        _runs.request_clear(rid)                     # a pane recorded after this closes at exit
        disarm = "AUTO-FEED left as it was"
        if holder is not None or st == "in_progress":
            try:                                     # a real stop: no train departs into it
                _settings.set_autofeed_enabled(False)
                disarm = "auto-feed disarmed"
            except Exception as exc:  # noqa: BLE001
                log.warning("/api/train/stop could not disarm autofeed (%s)", exc)
                disarm = "AUTO-FEED STILL ARMED (disarm failed)"
            gone = holder is None
            one = _stop_one(rid, f"⏹ Stopped by operator at {ts}"
                                 + (" (its engine was already gone)" if gone else ""),
                            slug=slug, lane_n=lane_n)
            how = "its engine was already gone" if gone else "engine halted"
        else:                                        # ⛔ and its run already over: tidy only
            one = {"run_id": rid, "card": c, "panes": 0,
                   "lock_freed": runlock.force_release(rid)}
            how = "its run had already ended (block reason kept)"
        if holder is None:                           # a LIVE run is ended by its own loop's
            try:                                     # abort — never orphaned under its driver
                _runs.mark_orphaned(rid)             # only flips a run still reading active
            except Exception as exc:  # noqa: BLE001
                log.warning("/api/train/stop: run %s not marked orphaned (%s)", rid, exc)
        closed = _panes.close_run_panes(rid)
        try:
            _tstatus.write()
        except Exception:  # noqa: BLE001
            pass
        note = (f"stopped & cleared run {rid} (lane {lane_n}): {how}; closed {closed} pane(s); "
                f"{'lock freed' if one['lock_freed'] else 'no lock was left'}; {disarm}")
        return {"ok": True, "card": one["card"], "autofeed": _settings.autofeed_enabled(),
                "lock_freed": one["lock_freed"],
                "stopped": [{"lane": lane_n, "run_id": rid, "lock_freed": one["lock_freed"],
                             "card": slug}],
                "note": note}

    def _dt_now() -> str:
        import datetime as _dt
        return _dt.datetime.now().astimezone().isoformat(timespec="seconds")

    def _run():
        import datetime as _dt
        from conveyor_engine import runlock, settings as _settings, status as _tstatus

        if card_slug:                                # ⛔ card's Stop & clear (its own rules)
            return _stop_card(card_slug)
        # 0) disarm the rails BEFORE anything else — a stop that leaves autofeed armed departs
        #    the next card within one tick. Never fatal: the halt below matters more than the
        #    toggle, so a write failure is reported, not raised.
        autofeed_off = False
        try:
            _settings.set_autofeed_enabled(False)
            autofeed_off = True
        except Exception as exc:  # noqa: BLE001
            log.warning("/api/train/stop could not disarm autofeed (%s)", exc)
        disarm = ("auto-feed disarmed" if autofeed_off else "AUTO-FEED STILL ARMED (disarm failed)")

        import train_store as tstore
        from conveyor_engine import runs as _runs

        locks = runlock.live_locks()
        targets = ({lane: locks[lane]} if lane is not None and lane in locks else {}) \
            if lane is not None else dict(locks)
        # A run whose ENGINE IS GONE (a `--live` driver killed mid-run, 2026-10-02 run _0008):
        # its card still reads 🚂 and its panes are up, but no live lock names it, so the lock
        # scan above finds nothing and the button the operator sees did nothing at all. Stop it
        # the same way — halt its panes, ⛔ the card, drop its stale lock — and stamp the run
        # `orphaned` so its lane's landing gate stops holding for it (runs.mark_orphaned).
        live_runs = {str(lk.get("run_id")) for lk in locks.values()}
        n_lanes = tstore.board_lanes()
        gone = []                                   # [(lane, run id, card slug)]
        for c in tstore.list_cards():
            rid = str(c.get("crew_id") or "")
            n = tstore.card_lane(c, n_lanes)
            if (c.get("status") != "in_progress" or not rid or rid in live_runs or n in locks
                    or (lane is not None and n != lane)):
                continue
            gone.append((n, rid, str(c.get("slug") or "")))
        if not targets and not gone:
            where = f" on lane {lane}" if lane is not None else ""
            return {"ok": True, "card": None, "autofeed": _settings.autofeed_enabled(),
                    "stopped": [], "note": f"no active run{where}; {disarm}"}
        ts = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        verdict = f"⏹ Stopped by operator at {ts}"
        stopped = []
        for n, lk in sorted(targets.items()):
            one = _stop_one(str(lk.get("run_id") or ""), verdict,
                            slug=str(lk.get("card_slug") or ""), lane_n=n)
            one["lane"] = n
            stopped.append(one)
        for n, rid, slug in sorted(gone):
            try:
                one = _stop_one(rid, f"{verdict} (its engine was already gone)", slug=slug, lane_n=n)
            except Exception as exc:  # noqa: BLE001 — the live lanes above are already stopped
                log.warning("/api/train/stop: engine-gone run %s (%s) not stopped (%s)", rid, slug, exc)
                continue
            one["lane"] = n
            one["engine_gone"] = True
            stopped.append(one)                     # it IS stopped — say so, whatever follows
            try:
                _runs.mark_orphaned(rid)
            except Exception as exc:  # noqa: BLE001 — the lane's hold then ends with its panes
                log.warning("/api/train/stop: run %s stopped but not marked orphaned (%s)", rid, exc)
        if not stopped:
            return {"ok": True, "card": None, "autofeed": _settings.autofeed_enabled(),
                    "stopped": [], "note": f"nothing could be stopped (see the log); {disarm}"}
        _tstatus.write()
        many = len(locks) + len(gone) > 1
        notes = [(f"stopped run {o['run_id']}" + (f" (lane {o['lane']})" if many or o['lane'] != 1 else "")
                  + (" — its engine was already gone" if o.get("engine_gone") else "")
                  + f"; halted {o['panes']} pane(s)") for o in stopped]
        note = ("; ".join(notes) + f"; {disarm}"
                + ("; run lock freed" if all(o["lock_freed"] for o in stopped)
                   else "; run lock was already free"))
        return {"ok": True, "card": stopped[0]["card"], "autofeed": _settings.autofeed_enabled(),
                "lock_freed": all(o["lock_freed"] for o in stopped),
                "stopped": [{k: o[k] for k in ("lane", "run_id", "lock_freed")} |
                            {"card": (o["card"] or {}).get("slug")} for o in stopped],
                "note": note}

    try:
        result = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/stop failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "stop failed"}, status_code=500)
    return JSONResponse(result, status_code=200)


@train_router.post("/api/train/rule/{slug}")
async def api_train_rule(slug: str, request: Request):
    """The operator RULES on ``slug``'s last run: ``{"text": "<ruling>"}`` appends exactly one
    ``OPERATOR RULING`` entry from the ``operator`` role (``trainctl rule``). A run HELD for the
    operator resumes on its driver's next poll, to the role its HOLD named; an ended blocked run
    keeps the ruling for ``trainctl resume``. Delegates to :mod:`conveyor_engine.resume`.
    400 on an unsafe slug / an empty ruling, 409 when the run's state refuses it."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)
    body, err = await _train_body(request)
    if err is not None:
        return err
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"ok": False, "error": "text: the ruling is required"},
                            status_code=400)
    from conveyor_engine import resume as _resume

    def _do():
        try:
            return ("ok", _resume.rule_card(slug, text))
        except _resume.ResumeRefused as exc:
            return ("refused", str(exc))

    try:
        kind, payload = await asyncio.to_thread(_do)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/rule failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "rule failed"}, status_code=500)
    if kind != "ok":
        return JSONResponse({"ok": False, "error": payload}, status_code=409)
    return JSONResponse({"ok": True, **payload}, status_code=200)


@train_router.post("/api/train/switch-coder/{slug}")
async def api_train_switch_coder(slug: str, request: Request):
    """The OPERATOR switches ``slug``'s live run to its SECOND CODER (CO2): ``{"reason": "…"}``
    appends exactly one ``CODER SWITCH: <reason>`` entry from the ``operator`` role
    (``trainctl switch-coder``) — the operator twin of ``bin/auditor switch-coder``. The engine
    reads the switch from the log at the run's next coder step. Delegates to
    :mod:`conveyor_engine.resume`. 400 on an unsafe slug / an empty reason, 409 when the run has
    no CO2, already switched, or is over."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)
    body, err = await _train_body(request)
    if err is not None:
        return err
    reason = body.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return JSONResponse({"ok": False, "error": "reason: why the run switches coder is required"},
                            status_code=400)
    from conveyor_engine import resume as _resume

    def _do():
        try:
            return ("ok", _resume.switch_coder_card(slug, reason))
        except _resume.ResumeRefused as exc:
            return ("refused", str(exc))

    try:
        kind, payload = await asyncio.to_thread(_do)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/switch-coder failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "switch-coder failed"}, status_code=500)
    if kind != "ok":
        return JSONResponse({"ok": False, "error": payload}, status_code=409)
    return JSONResponse({"ok": True, **payload}, status_code=200)


#: The driver threads ``POST /api/train/resume`` started (kept referenced so a finished task's
#: exception is logged, never garbage-collected mid-run).
_RESUME_TASKS: set = set()


@train_router.post("/api/train/resume/{slug}")
async def api_train_resume(slug: str):
    """RESUME ``slug``'s LAST run — it ENDED blocked — on its own worktree and branch
    (``trainctl resume``). The checks and the lane lock are taken HERE, synchronously, so a
    refusal is this request's answer (409 with the rule that refused it); the run itself is then
    driven off-thread in this process, exactly like an autofeed lane, and the response says where
    it resumes. Delegates to :mod:`conveyor_engine.resume`."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)
    from conveyor_engine import resume as _resume, runs as _runs

    def _claim():
        try:
            return ("ok", _resume.claim_resume(slug))
        except _resume.ResumeRefused as exc:
            return ("refused", str(exc))

    try:
        kind, plan = await asyncio.to_thread(_claim)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/resume failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "resume failed"}, status_code=500)
    if kind != "ok":
        return JSONResponse({"ok": False, "error": plan}, status_code=409)

    async def _drive():
        try:
            await asyncio.to_thread(_resume.run_claimed, plan, audit=lambda t: log.info(t))
        except Exception:  # noqa: BLE001 — the lock is released in run_claimed's finally
            log.exception("/api/train/resume: driving run %s failed", plan.run_id)

    task = asyncio.create_task(_drive())
    _RESUME_TASKS.add(task)
    task.add_done_callback(_RESUME_TASKS.discard)
    return JSONResponse({"ok": True, "run_id": plan.run_id, "lane": plan.lane,
                         "resume_at": plan.role, "role": _runs.ROLE_TOKEN[plan.role],
                         "from": plan.reason}, status_code=200)


@train_router.post("/api/train/card/{slug}/delete")
async def api_train_card_delete(slug: str):
    """Remove a card from the board."""
    import train_store as tstore
    if not tstore.valid_slug(slug):
        return JSONResponse({"ok": False, "error": "unsafe slug"}, status_code=400)

    def _do():
        with tstore.store_lock():
            _refuse_if_departing(slug, "deleted")
            return {"deleted": tstore.delete_card(slug), "slug": slug}

    return await _train_delegate(_do)


# ---------------------------------------------------------------------------
# TRAIN-MODULE: 🗄 CREW TRAIN HISTORY (T3a / relocated T3a.1) — a read-only home for
# closed-out run logs, so evidence has a viewer BEFORE T4b may auto-close any panes.
# The browsing UI now lives in the /closed page's tab strip (a fourth "Train History"
# tab, after "Closed Sessions"); this route is kept only as a redirect so old links
# (including the board's "history ▸" `/train_history#<run_id>` deep links) still work.
# Browsers preserve a request's URL fragment across a redirect whose Location has none,
# so `/train_history#<run_id>` lands on `/closed?tab=train-history#<run_id>` and the
# relocated JS's hashchange/openFromHash logic auto-opens that run's detail.
# Mirrors the ``/api/recordings`` shape above (§7e): both API handlers below only READ
# ``train_history`` (itself a read-only sibling over ``conveyor_engine.runs`` +
# ``observatory.normalize`` + ``train_store``), so no write-AST is added here.
# ---------------------------------------------------------------------------
@train_router.get("/train_history")
async def train_history_page(request: Request):
    """Deep-link redirect: the Train History browser now lives on /closed's tab strip."""
    return RedirectResponse(url="/closed?tab=train-history", status_code=307)


# ---- 🌿 kept train worktrees (the top bar's "Worktrees" chip) ---------------------------------
# A thin validator over conveyor_engine.worktrees, which owns every rule and every git call (the
# observatory's service code stays read-only). Listing is read-only; delete keeps the branch.
@train_router.get("/api/train/worktrees")
async def api_train_worktrees():
    """Every train worktree still on disk: run, card, status, in_use, changed count, size."""
    try:
        from conveyor_engine import worktrees as wt
        rows = await asyncio.to_thread(wt.list_worktrees)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/worktrees failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "could not list worktrees"}, status_code=500)
    return {"ok": True, "worktrees": rows,
            "total_bytes": sum(r.get("size_bytes") or 0 for r in rows),
            "changed": sum(1 for r in rows if r.get("changed"))}


@train_router.post("/api/train/worktrees/delete")
async def api_train_worktree_delete(request: Request):
    """Delete ONE kept worktree. Body {repo, run_id, force?}. 409 + the changed paths when it has
    uncommitted work and force is not set; 409 when a run still uses it. The branch is kept."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body must be an object"}, status_code=400)
    from conveyor_engine import worktrees as wt
    force = body.get("force") is True
    try:
        res = await asyncio.to_thread(wt.delete_worktree, body.get("repo"), body.get("run_id"),
                                      force=force)
    except wt.WorktreeError as exc:
        status = {"bad": 400, "notfound": 404, "busy": 409, "dirty": 409, "err": 500}.get(exc.code, 400)
        return JSONResponse({"ok": False, "error": str(exc), "code": exc.code,
                             "changes": exc.changes}, status_code=status)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/worktrees/delete failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "delete failed"}, status_code=500)
    log.info("train worktree deleted: %s (%s, force=%s)", res.get("path"), res.get("freed_bytes"), force)
    return {"ok": True, **res}


@train_router.get("/api/train/history")
async def api_train_history():
    """Every train run's meta, newest-first (§T3a)."""
    try:
        import train_history
        rows = await asyncio.to_thread(train_history.list_runs)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/history failed (%s)", exc)
        rows = []
    return JSONResponse({"runs": rows, "total": len(rows)})


@train_router.get("/api/train/history/{run_id}")
async def api_train_history_detail(run_id: str):
    """One run's meta + log text + raw run.json. 400 on a malformed id, 404 if missing."""
    import train_history
    try:
        data = await asyncio.to_thread(train_history.get_run, run_id)
    except train_history.InvalidRunId as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/train/history/%s failed (%s)", run_id, exc)
        return JSONResponse({"ok": False, "error": "operation failed"}, status_code=500)
    if data is None:
        return JSONResponse({"ok": False, "error": "run not found"}, status_code=404)
    return JSONResponse(data)
