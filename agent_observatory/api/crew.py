"""api.crew — Crew orchestration ("Crew Deck"): the /crew page + its write API.

Moved verbatim out of ``app.py`` (A5, architecture refactor), which re-exports
``_crew_prompt_boxes_state`` so its existing name stays reachable. Mount with::

    from api.crew import crew_router
    app.include_router(crew_router)

The route handlers do NO file writes and pass NO privileged token; they only call into
the ``crew`` package (a sibling of observatory/, the unscanned home of the orchestration
engine). The crew engine drives agents ONLY through ``observatory.actions``, so the
read-only self-check — which DOES scan ``api/`` since A1 — stays green here. Imports of
``crew`` stay LAZY (inside the handlers), exactly as they were in app.py: a crew-package
import problem must never abort startup of the read-only observer.

App-local state this category legitimately reads comes from ``runtime.state`` (A3):
``templates``/``_asset_v`` for the page render, ``_pane_state`` for the roster's visual
state, ``_iso_now`` for the generated_at stamps. Those are the SAME objects app.py
re-exports, so a test patching ``app._pane_state`` and a handler here still see one
object — but a test that needs THIS module's binding rebound patches
``api.crew._pane_state``, the same convention ``runtime.loops`` uses.

NB (preserved from app.py): ``/api/crew/prompt_boxes`` must stay ABOVE
``/api/crew/{crew_id}``, or that path param eats "prompt_boxes". Route order inside this
router is the app.py order, unchanged.
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from observatory import config
from runtime.state import _asset_v, _iso_now, _pane_state, templates

log = logging.getLogger("agent_observatory")

crew_router = APIRouter()


# Input checks for the crew write routes (CREWUI-13): a wrong JSON type used to reach the
# registry's string handling (role.upper(), preset.strip(), …) and come back as a bare 500, a
# null nudge text was typed into the pane as the literal "None", and an id outside the crew-id
# alphabet raised "unsafe crew_id" -> 500 instead of a plain "no such crew".
_NUDGE_MAX_CHARS = 20000
_CREATE_STR_FIELDS = ("preset", "goal", "engine", "target_repo", "base_ref", "runtime",
                      "research_mode", "box")


def _crew_id_ok(crew_id: str) -> bool:
    from crew.manifest import _CREW_ID_RE
    return bool(_CREW_ID_RE.match(str(crew_id or "")))


def _no_such_crew():
    return JSONResponse({"ok": False, "error": "no such crew"}, status_code=404)


def _create_body_error(body) -> str | None:
    if not isinstance(body, dict):
        return "body must be a JSON object"
    for key in _CREATE_STR_FIELDS:
        if body.get(key) is not None and not isinstance(body[key], str):
            return f"{key} must be a string"
    for key in ("assignments", "briefings", "spawn"):
        if body.get(key) is not None and not isinstance(body[key], dict):
            return f"{key} must be an object"
    if body.get("base_ref") is not None:
        # never option-shaped / multi-token text toward `git worktree add` (audit 2026-11-14 #7);
        # crew.workspace.prepare re-checks it and resolves it to a commit.
        from crew.workspace import ref_text_error
        bad_ref = ref_text_error(body["base_ref"])
        if bad_ref:
            return bad_ref
    return None


@crew_router.get("/crew", response_class=HTMLResponse)
async def crew_page(request: Request):
    """CREW page: pick robots, assign roles, Send-Pair, watch the orchestration."""
    try:
        return templates.TemplateResponse(
            request, "crew.html",
            {"poll_s": config.HOLO_TERMINAL_POLL_S, "asset_v": _asset_v()},
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("crew page render failed (%s)", exc)
        return HTMLResponse("<h1>agent observatory</h1><p>crew template unavailable</p>",
                            status_code=200)


@crew_router.get("/api/crew/presets")
async def api_crew_presets():
    from crew import presets as _presets
    return {"presets": [
        {"code": p.code, "label": p.label, "engine": p.engine,
         "order": list(p.order), "min_agents": p.min_agents, "topology": p.topology,
         "dynamic_roles": p.dynamic_roles}
        for p in _presets.PRESETS.values()
    ], "default": _presets.DEFAULT_PRESET}


def _without_train_panes(robots: list) -> list:
    """Drop the panes the train drives itself: it spawned them and closes them on its own schedule,
    so a crew must never be offered one.

    Any one signal is enough. The run registry counts every status, because a finished run's panes
    stay open until the delayed auto-close and a blocked run's stay up as evidence. It only reads
    the newest runs, so a cwd under a train worktree catches an older run's pane. Pre-flight and
    calibration scratch panes are in no run and share one tmp cwd."""
    from conveyor_engine.calibration import scratch_path
    from conveyor_engine.pane_info import pane_train_info
    from loop_engine.enrollment import owner_of
    from loop_engine.models import PaneSnapshot

    registered = pane_train_info()
    scratch = scratch_path()

    def is_train(robot: dict) -> bool:
        pane_id, cwd = str(robot.get("pane_id") or ""), str(robot.get("cwd") or "")
        return (pane_id in registered or cwd == scratch
                or owner_of(PaneSnapshot(pane_id=pane_id, cwd=cwd)) == "train")

    return [robot for robot in robots if not is_train(robot)]


@crew_router.get("/api/crew/roster")
async def api_crew_roster():
    from crew import get_registry
    try:
        robots = await asyncio.to_thread(lambda: _without_train_panes(get_registry().roster()))
        from gallery_store import store as gstore
        from operator_settings import store as _ops
        try:
            bindings = _ops.effective_gallery_settings()["terminal_bindings"]
        except Exception:
            bindings = {}
        for robot in robots:
            key = robot.get("pane_id") or robot.get("addr")
            visual = _pane_state.visual_state(key) or "idle"
            try:
                target_id, binding_source = gstore.target_for_terminal(
                    key or "", robot.get("command", ""), robot.get("agent_kind", ""), bindings)
            except Exception:
                target_id = gstore.target_id_for_runtime(
                    robot.get("command", ""), robot.get("agent_kind", ""))
                binding_source = "runtime"
            media = gstore.resolved_media(target_id, visual)
            robot["visual_state"] = visual
            robot["visual_reason"] = _pane_state.visual_reason(key)
            robot["media_target_id"] = target_id
            robot["media_set_id"] = media.pop("set_id", None)
            robot["media_binding_source"] = binding_source
            robot["media"] = media
        return {"robots": robots, "generated_at": _iso_now()}
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew/roster failed (%s)", exc)
        return JSONResponse({"robots": [], "error": str(exc)}, status_code=200)


@crew_router.get("/api/crew/briefing-files")
async def api_crew_briefing_files():
    """*.md files the operator can attach as a role's custom brief (path-contained)."""
    from crew import get_registry
    try:
        return {"files": await asyncio.to_thread(get_registry().briefing_files)}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"files": [], "error": str(exc)}, status_code=200)


# --- CREW ENGINE prompt boxes (S1-S6) — NOT the Crew Train's (/api/train/prompts) -----------
# The operator-editable ROLE-INSTRUCTION body of every role slot of every boxed preset. Storage
# is crew/prompt_boxes.py (one .txt per slot); this pair is the read/write surface the /crew
# page's "CREW engine prompt boxes" panel talks to. A box of a WIRED preset (roles.WIRED_BOX_PRESETS
# — S1–S7, and the research presets R8/R9) is SERVED to that crew's agents: via roles.operator_body
# for S1–S7, via roles.research_body into the research brief for R8/R9. An unwired preset's boxes
# are editable but reach no crew until its wiring card lands, which is why every preset carries a
# `wired` flag: the UI says which is which, instead of a hand-written claim that goes stale.
# NB: both routes must stay ABOVE /api/crew/{crew_id}, or that path param eats "prompt_boxes".
def _crew_prompt_boxes_state():
    """Every boxed preset + its slots' saved bodies, built-in defaults and seeded defaults.

    Three sources per box, and they are three different things:

    * ``body``           — what the operator SAVED: the LIVE tree, what a crew is actually served
      (the shipped tree seeds every box, so this is normally non-empty);
    * ``default``        — the BUILT-IN role duty the engine renders when a box is EMPTY, which is
      what the UI shows as the textarea's placeholder (so ``clear`` = fall back to this);
    * ``seeded_default`` — the operator-seeded BACKUP body from ``crew/prompt_boxes_defaults/``
      (``""`` when that tree has no seed for this box), which is what "Load defaults" fills the
      textarea with — a client-side fill; only Save prompts persists it.

    ``seeded_default`` is a per-box key rather than a parallel ``defaults`` map on purpose: it is
    ADDITIVE (every key an older client reads is untouched, so the payload stays backward
    compatible), and it keeps the seed next to the box it belongs to — one lookup for the editor,
    no second structure to keep in sync with the slot list. It is deliberately NOT called
    ``defaults``: that would sit one character away from ``default`` (the built-in duty) on the
    same object, and the two are opposite sources — the footgun is not worth the shorter name.
    """
    from crew import presets as _presets, prompt_boxes as _pb
    from crew.models import ROLE_TITLES
    from crew.roles import RESEARCH_DEFAULTS, ROLE_DUTIES, WIRED_BOX_PRESETS

    def _box(preset: str, slot: str) -> dict:
        role, _, flavour = slot.partition("-")
        if role != "RS":          # CO-1/AU-2 are per-PANE slots, not flavours of a role
            flavour = ""
        pr = _presets.PRESETS[preset]
        title = ROLE_TITLES.get(role, role)
        if pr.engine == "R":
            # R9 (has an SY role): one box per role KIND (prompt_boxes.RESEARCH_SLOTS) — RS to
            # every researcher, SY to the synthesizer. R8 (no SY role): one box per AGENT, RS-1 /
            # RS-2; the LAST researcher writes the synthesis from the section at its box's end.
            n_rs = sum(1 for c in pr.order if c == "RS")
            if flavour.isdigit():
                glyph = "①②③④⑤⑥⑦⑧⑨"[int(flavour) - 1] if 1 <= int(flavour) <= 9 else flavour
                last = int(flavour) == n_rs
                title = f"Agent {glyph} — Researcher" + (" + synthesis" if last else "")
                served = (f"agent {glyph} only — researches, then writes the synthesis "
                          "(keep the PHASE 2 — SYNTHESIS section at the end)" if last
                          else f"agent {glyph} only — researches")
            else:
                served = {
                    "RS": "served to every researcher of the crew",
                    "SY": "served to the synthesizer",
                }.get(slot, "")
            default = RESEARCH_DEFAULTS.get(role, "")
        else:
            served = {
                "repo": "served when the crew HAS a repo to work in "
                        "(research mode: repo — or auto with a target repo)",
                "fresh": "served when the crew has NO repo "
                         "(research mode: fresh — or auto without a target repo)",
            }.get(flavour, "")
            default = ROLE_DUTIES.get(role, "")
        return {"slot": slot, "role": role, "flavour": flavour,
                "title": title, "served_when": served,
                "body": _pb.read(preset, slot) or "",
                "default": default,
                "seeded_default": _pb.read_default(preset, slot) or ""}

    presets_out = []
    for code in _pb.boxed_presets():
        # .get, not [code]: a preset code that is not in the table is SKIPPED, never a KeyError.
        # A RETIRED code (S8/S9) reaches no crew any more, but it survives in the crew.md of every
        # crew that ran under it — and an editor panel is not worth taking a page down for. The
        # rule is the same one prompt_boxes.read() keeps: an unknown preset is "nothing to serve",
        # not a crash.
        pr = _presets.PRESETS.get(code)
        if pr is None:
            continue
        presets_out.append({
            "code": pr.code, "label": pr.label, "engine": pr.engine,
            "order": list(pr.order),
            # Straight from roles.WIRED_BOX_PRESETS — the SAME tuple the engine consults, so the
            # panel's "not served yet" badge can never drift from what a crew is really served.
            # (It drifted before: both pages carried a hand-written note calling the whole feature
            # a placeholder, long after S1–S5 were wired. Copy that RESTATES a source of truth goes
            # stale; copy that READS it cannot.)
            "wired": pr.code in WIRED_BOX_PRESETS,
            "boxes": [_box(code, slot) for slot in _pb.slots(code)],
        })
    return {"presets": presets_out, "max_chars": _pb.MAX_BOX_CHARS}


@crew_router.get("/api/crew/prompt_boxes")
async def api_crew_prompt_boxes_get():
    """All CREW-engine prompt boxes: per preset (S1-S7, R8/R9), per slot, body + BOTH default sources.

    Per box: ``body`` (the saved/live text), ``default`` (the built-in duty an empty box falls back
    to — the placeholder) and ``seeded_default`` (the read-only operator seed from
    ``crew/prompt_boxes_defaults/``, ``""`` when unseeded) — the source "Load defaults" fills from.
    Per preset: ``wired`` — whether a crew of that preset is actually SERVED its boxes today
    (``roles.WIRED_BOX_PRESETS``); the panel badges the ones that are not.
    """
    try:
        data = await asyncio.to_thread(_crew_prompt_boxes_state)
        return JSONResponse({"ok": True, **data})
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew/prompt_boxes failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc), "presets": [], "max_chars": 0},
                            status_code=500)


@crew_router.post("/api/crew/prompt_boxes")
async def api_crew_prompt_boxes_save(request: Request):
    """Save ONE box: ``{preset, role, body}``.

    ``role`` is the SLOT name (``CO``, ``CO-1``, ``RS-repo``…). An unknown preset/role or an
    oversized body is REJECTED (400, never truncated); a blank body CLEARS the box, which reads
    back as the built-in default. Returns the freshly stored body + that slot's default.

    The ONLY write surface for a box, and it writes ONE tree: the live ``crew/prompt_boxes/``.
    The seeded ``crew/prompt_boxes_defaults/`` mirror is never touched here (nor anywhere else in
    the app) — "Load defaults" is a client-side fill that comes BACK through this route as an
    ordinary save, which is what keeps the backup a backup.
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "body must be an object"}, status_code=400)
    preset, role, text = body.get("preset"), body.get("role"), body.get("body")
    if not isinstance(preset, str) or not isinstance(role, str) or not preset or not role:
        return JSONResponse({"ok": False, "error": "body must include 'preset' and 'role'"},
                            status_code=400)
    if not isinstance(text, str):
        return JSONResponse({"ok": False, "error": "'body' must be a string"}, status_code=400)

    def _run():
        from crew import presets as _presets, prompt_boxes as _pb
        from crew.roles import RESEARCH_DEFAULTS, ROLE_DUTIES
        try:
            stored = _pb.write(preset, role, text)
        except _pb.InvalidBox as exc:
            return ("bad", str(exc))
        except OSError as exc:
            return ("err", str(exc))
        base = role.strip().replace("#", "-").upper().partition("-")[0]
        pr = _presets.get(preset)       # write() just validated it, so it is a known preset
        default = (RESEARCH_DEFAULTS.get(base, "") if pr is not None and pr.engine == "R"
                   else ROLE_DUTIES.get(base, ""))
        return ("ok", {"preset": preset.strip().upper(), "role": role.strip(),
                       "body": stored, "default": default})

    try:
        kind, payload = await asyncio.to_thread(_run)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew/prompt_boxes save failed (%s)", exc)
        return JSONResponse({"ok": False, "error": "save failed"}, status_code=500)
    if kind == "bad":
        return JSONResponse({"ok": False, "error": payload}, status_code=400)
    if kind == "err":
        return JSONResponse({"ok": False, "error": payload}, status_code=500)
    return JSONResponse({"ok": True, **payload})


@crew_router.get("/api/crew")
async def api_crew_list():
    from crew import get_registry
    try:
        return {"crews": await asyncio.to_thread(get_registry().list_states),
                "generated_at": _iso_now()}
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"crews": [], "error": str(exc)}, status_code=200)


# NB: must stay ABOVE /api/crew/{crew_id} (below), or that path param eats "live_count".
@crew_router.get("/api/crew/live_count")
async def api_crew_live_count():
    """The live-crew count for the /train bar's badge beside ⟳ Restart obs: O(1), a single small
    read of ``.live_index.json`` (crew.manifest.read_live_index) — NEVER a full crew scan.

    ``live: null`` (index missing/corrupt) is a distinct signal from ``live: 0`` (a real, common
    "no crew is live" state) — the UI shows "—" on null, not a false zero."""
    from crew import manifest as _crew_manifest
    try:
        ids = await asyncio.to_thread(_crew_manifest.read_live_index)
        return {"live": (len(ids) if ids is not None else None), "ids": ids or []}
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew/live_count failed (%s)", exc)
        return JSONResponse({"live": None, "ids": [], "error": str(exc)}, status_code=200)


@crew_router.post("/api/crew")
async def api_crew_create(request: Request):
    from crew import get_registry
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    bad = _create_body_error(body)
    if bad:
        return JSONResponse({"ok": False, "error": bad}, status_code=400)
    try:
        res = await asyncio.to_thread(
            get_registry().create,
            preset=body.get("preset"), goal=body.get("goal", ""),
            assignments=body.get("assignments", {}),
            engine=body.get("engine"), target_repo=body.get("target_repo"),
            base_ref=body.get("base_ref", "HEAD"), briefings=body.get("briefings"),
            # spawn-per-role mode (CLI/skill): fresh autonomous agents instead of
            # pre-assigned panes. The web UI sends `assignments`; the CLI sends these.
            spawn=body.get("spawn"), runtime=body.get("runtime"),
            # spawn mode only: {ROLE: "model[:effort]"} a role's agent STARTS on (start flags,
            # never a typed /model — crew/runtime_args.py); validated before anything spawns.
            models=body.get("models"),
            # which RS prompt box this crew gets (auto|repo|fresh) — recorded on the crew
            # record; only the /crew form's RS presets send it, absent = "auto".
            research_mode=body.get("research_mode"),
            # 🪤 LOCAL-ONLY trap pointer (HA-S-E): the $BOX for jailed `local` soldiers.
            # create() calls arena.prepare_box() which VALIDATES it server-side (refuses any
            # path outside ARENA_RUNS_DIR / a symlink) BEFORE any spawn; inert for claude/codex.
            box=body.get("box"),
        )
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew create failed (%s)", exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@crew_router.post("/api/crew/{crew_id}/send_pair")
async def api_crew_send_pair(crew_id: str):
    from crew import get_registry
    if not _crew_id_ok(crew_id):
        return _no_such_crew()
    try:
        res = await get_registry().send_pair(crew_id)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew/%s/send_pair failed (%s)", crew_id, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@crew_router.get("/api/crew/{crew_id}")
async def api_crew_get(crew_id: str):
    from crew import get_registry, manifest as _manifest, sensing as _sensing
    from crew.models import role_token
    if not _crew_id_ok(crew_id):
        return _no_such_crew()
    try:
        st = await asyncio.to_thread(get_registry().get_state, crew_id)
        if st is None:
            return JSONResponse({"ok": False, "error": "no such crew"}, status_code=404)
        tokens = [role_token(c) for c in st.order]
        log_path = _manifest.log_path(crew_id)
        aboard = await asyncio.to_thread(_sensing.join_status, log_path, tokens)
        tail = await asyncio.to_thread(_sensing.log_tail, log_path, 30)
        missing = [t for t in tokens if not aboard.get(t)]
        return {"ok": True, "state": st.to_dict(), "aboard": aboard,
                "missing": missing, "log_tail": tail}
    except Exception as exc:  # noqa: BLE001
        log.warning("/api/crew/%s get failed (%s)", crew_id, exc)
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@crew_router.post("/api/crew/{crew_id}/abort")
async def api_crew_abort(crew_id: str):
    from crew import get_registry
    if not _crew_id_ok(crew_id):
        return _no_such_crew()
    try:
        res = await get_registry().abort(crew_id)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@crew_router.post("/api/crew/{crew_id}/resume")
async def api_crew_resume(crew_id: str):
    """Resume a BLOCKED crew — flip it back to running and re-drive the engine from the role
    that was active when it stopped (operator un-stuck it / cleared a BLOCKER / pause cap fired)."""
    from crew import get_registry
    if not _crew_id_ok(crew_id):
        return _no_such_crew()
    try:
        res = await get_registry().resume_blocked(crew_id)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@crew_router.post("/api/crew/{crew_id}/close")
async def api_crew_close(crew_id: str):
    """Close (kill) a FINISHED crew's agent panes — cleanup after DONE. Refuses a still-
    running crew (abort it first)."""
    from crew import get_registry
    if not _crew_id_ok(crew_id):
        return _no_such_crew()
    try:
        res = await get_registry().close_panes(crew_id)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)


@crew_router.post("/api/crew/{crew_id}/nudge")
async def api_crew_nudge(crew_id: str, request: Request):
    from crew import get_registry
    if not _crew_id_ok(crew_id):
        return _no_such_crew()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad json"}, status_code=400)
    role = body.get("role", "") if isinstance(body, dict) else None
    text = body.get("text", "") if isinstance(body, dict) else None
    if not isinstance(role, str) or not role.strip() or not isinstance(text, str) or not text.strip():
        return JSONResponse({"ok": False, "error": "role and text must be non-empty strings"},
                            status_code=400)
    if len(text) > _NUDGE_MAX_CHARS:
        return JSONResponse({"ok": False, "error": f"text is longer than {_NUDGE_MAX_CHARS} characters"},
                            status_code=413)
    try:
        res = await get_registry().nudge(crew_id, role, text)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
