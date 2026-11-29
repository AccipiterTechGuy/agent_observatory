"""LLM Lab FastAPI router — self-contained, mount with::

    from llm_lab.router import lab_router
    app.include_router(lab_router)

Routes (all under the host app, no prefix):

  GET  /lab                     serve the lab HTML page
  GET  /lab/assets/{path}       serve the page's JS/CSS

  GET  /api/lab/models          registry rows + derived availability/active
  GET  /api/lab/status          active model, running?, port, VRAM, ready
  POST /api/lab/start           {model_id?} start server (VRAM-checked)
  POST /api/lab/stop            stop the running server
  POST /api/lab/switch          {model_id} stop current + start new
  GET  /api/lab/settings        ?model_id=... read one registry row's settings
  POST /api/lab/settings        {model_id, fields:{...}} persist row settings
  POST /api/lab/chat            SSE chat completion from the active server
  POST /api/lab/chat/agent      501 — tool-call loop not ported yet

  GET  /api/lab/presets         presets.yaml
  GET  /api/lab/runs            list past sessions
  GET  /api/lab/runs/{id}       replay a session
  DELETE /api/lab/runs/{id}     delete a session
  GET  /api/lab/runs/{id}/thinking   replay persisted thinking
  POST /api/lab/runs/append     append an event to a session
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import tempfile
import threading
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from common import atomic
from observatory.platform import make_shared_reader

from . import server_ctl
from .chat import sse_response, stream_chat
from .config import (
    LAB_ROOT, REGISTRY_PATH, load_config, load_presets, load_registry,
)
from .runs import (
    append_event, check_session_id, delete_session, list_sessions, new_session_id, read_session,
)


lab_router = APIRouter()
_cfg = load_config()

FRONTEND_DIR = LAB_ROOT / "frontend"
ASSETS_DIR = FRONTEND_DIR / "assets"


# ---------- page + assets ----------

@lab_router.get("/lab")
def lab_page() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "lab.html")


@lab_router.get("/lab/assets/{path:path}")
def lab_assets(path: str) -> FileResponse:
    resolved = (ASSETS_DIR / path).resolve()
    try:
        resolved.relative_to(ASSETS_DIR.resolve())
    except ValueError:
        raise HTTPException(403, "forbidden")
    if not resolved.exists() or not resolved.is_file():
        raise HTTPException(404, f"asset not found: {path}")
    return FileResponse(resolved)


# ---------- models / status / lifecycle ----------

@lab_router.get("/api/lab/models")
def api_lab_models() -> dict:
    reg = load_registry()
    state = server_ctl.lab_state(_cfg)
    active_id = state.get("model_id")
    default_id = None
    out = []
    for m in reg.get("models") or []:
        path_ok = bool(m.get("path")) and Path(m["path"]).exists()
        mmproj = m.get("mmproj_path")
        mmproj_ok = bool(mmproj) and Path(mmproj).exists()
        not_blocked = m.get("available", True) and not m.get("load_error")
        if m.get("is_default"):
            default_id = m.get("id")
        out.append({
            "id": m.get("id"),
            "name": m.get("name"),
            "family": m.get("family"),
            "params": m.get("params"),
            "quant": m.get("quant"),
            "size_gb": m.get("size_gb"),
            "vram_mib": m.get("vram_mib"),
            "supports_tools": m.get("supports_tools"),
            "supports_vision": m.get("supports_vision", False),
            "recommended_ctx": m.get("recommended_ctx"),
            "recommended_kv_quant": m.get("recommended_kv_quant"),
            # the spec editor shows and re-saves these: absent here, an untouched Save erased them
            "port": m.get("port"),
            "recommended_n_cpu_moe": m.get("recommended_n_cpu_moe"),
            "reasoning_format": m.get("reasoning_format", ""),
            "notes": m.get("notes", ""),
            "is_default": bool(m.get("is_default")),
            "available": bool(path_ok and not_blocked),          # derived: can it start now?
            "registry_available": bool(m.get("available", True)),  # the stored flag the spec edits
            "active": (m.get("id") == active_id),
            "path": m.get("path"),
            "engine": server_ctl.engine_of(m),
            "path_exists": path_ok,
            "mmproj_path": mmproj,
            "mmproj_path_exists": mmproj_ok,
        })
    return {"models": out, "active_model_id": active_id, "default_model_id": default_id}


@lab_router.get("/api/lab/status")
def api_lab_status() -> dict:
    st = server_ctl.status(_cfg)
    lab = st["lab"]
    return {
        "running": lab["running"],
        "ready": lab["ready"],
        "active_model_id": lab["model_id"],
        "pid": lab["pid"],
        "port": lab["port"],
        "vram_free_mib": st["vram_free_mib"],
        "vram_total_mib": st["vram_total_mib"],
        "thinking": server_ctl.get_thinking(),   # shared relaunch toggle (LAB + HoloChat)
    }


@lab_router.get("/api/lab/ping")
def api_lab_ping() -> dict:
    """Lightweight lab liveness for the shared header indicator.

    Same source as /api/lab/status but WITHOUT the nvidia-smi VRAM probe, so it is cheap
    to poll every few seconds from every open page/tab. Returns the running/ready flags
    and the loaded model name (used for the indicator text AND the harness pane label).
    """
    lab = server_ctl.lab_state(_cfg)
    return {
        "running": lab["running"],
        "ready": lab["ready"],
        "model": server_ctl.loaded_model_id(_cfg, lab) if lab["ready"] else None,
        "port": lab["port"],
        "thinking": server_ctl.get_thinking(),   # model-reasoning default (shared toggle, LAB + HoloChat)
    }


#: start / stop / switch / thinking-relaunch, one at a time. They now run in worker threads (LAB-02),
#: so without this a Stop or Switch pressed during a boot would interleave with it. A second one
#: while one runs is refused 409, never queued behind a multi-minute boot.
_LIFECYCLE_LOCK = threading.Lock()
_BUSY = {"ok": False, "error": "another lab start / stop / switch is still running — try again when it finishes"}


async def _lifecycle(fn, *args, **kwargs):
    if not _LIFECYCLE_LOCK.acquire(blocking=False):
        return None
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    finally:
        _LIFECYCLE_LOCK.release()


@lab_router.post("/api/lab/start")
async def api_lab_start(req: Request) -> JSONResponse:
    try:
        body = await req.json()
    except Exception:
        body = {}
    model_id = body.get("model_id") if isinstance(body, dict) else None
    # start/switch/relaunch block for up to minutes (nvidia-smi, port probes, the readiness poll):
    # run them in a worker thread so the event loop — every other page — keeps answering (LAB-02).
    res = await _lifecycle(server_ctl.start_lab, _cfg, model_id=model_id)
    if res is None:
        return JSONResponse(_BUSY, status_code=409)
    # 400 = invalid request (unknown model); 409 = conflict (already running / VRAM / port).
    code = 200 if res.get("ok") else (400 if "not found in registry" in (res.get("error") or "") else 409)
    return JSONResponse(res, status_code=code)


@lab_router.post("/api/lab/stop")
async def api_lab_stop():
    res = await _lifecycle(server_ctl.stop_lab, _cfg)
    if res is None:
        return JSONResponse(_BUSY, status_code=409)
    return res


@lab_router.post("/api/lab/switch")
async def api_lab_switch(req: Request) -> JSONResponse:
    try:
        body = await req.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object body required")
    model_id = body.get("model_id")
    if not model_id or not isinstance(model_id, str):
        raise HTTPException(400, "body.model_id required")
    res = await _lifecycle(server_ctl.switch_lab, _cfg, model_id=model_id)
    if res is None:
        return JSONResponse(_BUSY, status_code=409)
    # 400 = invalid request (unknown model); 409 = conflict (VRAM / port / launch).
    code = 200 if res.get("ok") else (400 if "not found in registry" in (res.get("error") or "") else 409)
    return JSONResponse(res, status_code=code)


@lab_router.get("/api/lab/thinking")
def api_lab_thinking_get() -> dict:
    """Current model-thinking default (True = the loaded model reasons before answering)."""
    return {"thinking": server_ctl.get_thinking()}


@lab_router.post("/api/lab/thinking")
async def api_lab_thinking_set(req: Request) -> JSONResponse:
    """Toggle the loaded model's thinking on/off by RELAUNCHING it with the matching launch flag, so
    the change reaches the live HoloChat pane (which talks to llama-server via LiteLLM), not just the
    Lab chat box. Body: {on: bool}. 200 on success, 409 if the relaunch can't proceed."""
    try:
        body = await req.json()
    except Exception:
        body = None
    on = body.get("on") if isinstance(body, dict) else None
    if not isinstance(on, bool):
        # A missing / garbled body used to read as on=false and RELAUNCH the model (LAB-06).
        raise HTTPException(400, "body {on: true|false} required")
    res = await _lifecycle(server_ctl.set_thinking_and_relaunch, _cfg, on)
    if res is None:
        return JSONResponse(_BUSY, status_code=409)
    return JSONResponse(res, status_code=200 if res.get("ok") else 409)


# ---------- per-model registry settings ----------

_EDITABLE_STRING = {
    "name", "path", "mmproj_path", "family", "params", "quant",
    "recommended_kv_quant", "reasoning_format", "notes",
}
_EDITABLE_INT = {"recommended_ctx", "vram_mib", "port", "recommended_n_cpu_moe"}
_EDITABLE_FLOAT = {"size_gb", "decode_tps"}
_EDITABLE_BOOL = {"available", "supports_tools", "supports_vision", "is_default"}
_EDITABLE = _EDITABLE_STRING | _EDITABLE_INT | _EDITABLE_FLOAT | _EDITABLE_BOOL


def _as_bool(v) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "on"}
    return bool(v)


@lab_router.get("/api/lab/settings")
def api_lab_settings_get(model_id: str = "") -> dict:
    if not model_id:
        raise HTTPException(400, "query param model_id required")
    reg = load_registry()
    row = next((m for m in (reg.get("models") or []) if m.get("id") == model_id), None)
    if not row:
        raise HTTPException(404, f"model not found in registry: {model_id!r}")
    return {"model_id": model_id, "settings": row}


@lab_router.post("/api/lab/settings")
async def api_lab_settings_set(req: Request) -> JSONResponse:
    try:
        body = await req.json()
    except Exception:
        raise HTTPException(400, "JSON object body required")
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object body required")
    model_id = body.get("model_id")
    fields = body.get("fields")
    if not model_id or not isinstance(model_id, str):
        raise HTTPException(400, "body.model_id required")
    if not isinstance(fields, dict):
        raise HTTPException(400, "body.fields object required")

    res = await asyncio.to_thread(_apply_settings_locked, model_id, fields)
    if isinstance(res, JSONResponse):
        return res
    row, note = res
    active_id = (await asyncio.to_thread(server_ctl.lab_state, _cfg)).get("model_id")
    return JSONResponse({
        "ok": True,
        "model": row,
        "active": active_id == model_id,
        "note": note,
    })


#: One settings write at a time (the read-modify-write of the whole registry file).
_REGISTRY_WRITE_LOCK = threading.Lock()
#: Fields that can never be negative (sizes, speeds, a layer count).
_NON_NEGATIVE = {"size_gb", "decode_tps", "recommended_n_cpu_moe"}


def _write_registry_atomic(text: str) -> None:
    """Temp file + fsync + os.replace: a reader sees the old or the new registry, never an empty
    or half-written one (LAB-05)."""
    fd, tmp = tempfile.mkstemp(dir=str(REGISTRY_PATH.parent), prefix=".registry.", suffix=".tmp")
    try:
        try:
            os.chmod(tmp, REGISTRY_PATH.stat().st_mode & 0o7777)   # keep the file's own mode
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        atomic.replace(tmp, REGISTRY_PATH)   # retried while a reader holds it open (Windows)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _apply_settings_locked(model_id: str, fields: dict):
    with _REGISTRY_WRITE_LOCK:
        return _apply_settings(model_id, fields)


def _apply_settings(model_id: str, fields: dict):
    """Validate ``fields`` against the row and persist. Returns ``(row, note)`` or an error
    JSONResponse. Raises HTTPException for a bad request. Nothing is written on any error."""
    import yaml as _yaml

    original = make_shared_reader().read_text(REGISTRY_PATH, encoding="utf-8")
    data = _yaml.safe_load(original) or {}
    rows = data.get("models") or []
    row = next((m for m in rows if m.get("id") == model_id), None)
    if not row:
        raise HTTPException(404, f"model not found in registry: {model_id!r}")

    field_errors: dict[str, str] = {}
    for key, value in fields.items():
        if key not in _EDITABLE:
            raise HTTPException(400, f"field not editable: {key!r}")
        if key == "is_default" and _as_bool(value):
            for other in rows:
                other["is_default"] = other is row
            continue
        if key in _EDITABLE_STRING:
            text = str(value or "").strip()
            if key in {"mmproj_path", "reasoning_format", "notes"} and not text:
                row.pop(key, None)
            else:
                row[key] = text
        elif key in _EDITABLE_INT:
            if value in ("", None):
                row.pop(key, None)
            else:
                try:
                    if isinstance(value, float) and not math.isfinite(value):
                        raise ValueError(value)
                    row[key] = int(value)
                    if key in _NON_NEGATIVE and row[key] < 0:
                        field_errors[key] = "must be >= 0"
                except (TypeError, ValueError, OverflowError):
                    field_errors[key] = "must be an integer"
        elif key in _EDITABLE_FLOAT:
            if value in ("", None):
                row.pop(key, None)
            else:
                try:
                    num = float(value)
                except (TypeError, ValueError, OverflowError):
                    field_errors[key] = "must be a number"
                else:
                    if not math.isfinite(num):
                        field_errors[key] = "must be a finite number"
                    elif key in _NON_NEGATIVE and num < 0:
                        field_errors[key] = "must be >= 0"
                    else:
                        row[key] = num
        elif key in _EDITABLE_BOOL:
            row[key] = _as_bool(value)

    if row.get("port") is not None and "port" not in field_errors:
        try:
            if not (1 <= int(row["port"]) <= 65535):
                field_errors["port"] = "must be in [1, 65535]"
        except (TypeError, ValueError, OverflowError):
            field_errors["port"] = "must be an integer"
    if row.get("recommended_ctx") is not None and "recommended_ctx" not in field_errors:
        try:
            if int(row["recommended_ctx"]) < 512:
                field_errors["recommended_ctx"] = "must be >= 512"
        except (TypeError, ValueError, OverflowError):
            field_errors["recommended_ctx"] = "must be an integer"
    if row.get("vram_mib") is not None and "vram_mib" not in field_errors:
        try:
            if int(row["vram_mib"]) < 1:
                field_errors["vram_mib"] = "must be >= 1"
        except (TypeError, ValueError, OverflowError):
            field_errors["vram_mib"] = "must be an integer"

    path_text = str(row.get("path") or "").strip()
    if row.get("available", True):
        if not path_text:
            field_errors["path"] = "required when available is true"
        elif not Path(path_text).exists():
            field_errors["path"] = "path does not exist"

    if field_errors:
        return JSONResponse(
            {"ok": False, "error": "validation failed", "field_errors": field_errors},
            status_code=400,
        )

    note = "saved to registry; restart this model for runtime fields to apply"
    # safe_dump cannot keep YAML comments, and this gitignored file carries hand-measured notes
    # nothing else restores. Keep the commented version beside it before the first rewrite.
    # Written ONCE: after the first save the file has no comments, and a later save whose values
    # contain '#' must never overwrite the commented copy with a comment-less one.
    backup = REGISTRY_PATH.with_name(REGISTRY_PATH.name + ".with-comments.bak")
    if "#" in original and not backup.exists():          # full-line or inline comments
        backup.write_text(original, encoding="utf-8")
        note += f"; the file's comments were kept in {backup.name}"
    _write_registry_atomic(_yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
    return row, note


# ---------- chat ----------

@lab_router.post("/api/lab/chat")
async def api_lab_chat(req: Request):
    body = await req.json()
    messages = body.get("messages") or []
    if not messages:
        raise HTTPException(400, "messages[] required")

    session_id = body.get("session_id") or new_session_id()
    try:
        check_session_id(session_id)
    except ValueError as e:
        raise HTTPException(400, str(e))

    sys_override = body.get("system_prompt")
    if sys_override is not None:
        if isinstance(sys_override, str) and sys_override.strip():
            if not messages or messages[0].get("role") != "system":
                messages = [{"role": "system", "content": sys_override}, *messages]
            else:
                messages[0] = {"role": "system", "content": sys_override}
    elif messages and messages[0].get("role") != "system" and _cfg.chat.system_prompt:
        messages = [{"role": "system", "content": _cfg.chat.system_prompt}, *messages]

    lab = await asyncio.to_thread(server_ctl.lab_state, _cfg)
    if not lab["ready"]:
        raise HTTPException(503, "Lab server is not ready. Start a model from the Lab page first.")

    try:
        temperature = float(body.get("temperature", _cfg.chat.temperature))
        top_p = float(body.get("top_p", _cfg.chat.top_p))
        max_tokens = int(body.get("max_tokens", _cfg.chat.max_tokens))
    except (TypeError, ValueError):
        raise HTTPException(400, "temperature/top_p must be numbers and max_tokens an integer")
    enable_thinking = bool(body.get("enable_thinking", False))

    # Extract the new user turn for persistence (the LLM still gets the full
    # `messages` array below for context). One clean role-tagged record per turn:
    # we persist the just-sent user message here, and the assistant reply will be
    # persisted in chat.py once the stream completes (see `_persist_assistant`).
    new_user_msg = None
    for m in reversed(messages):
        if m.get("role") == "user":
            new_user_msg = m
            break
    new_user_content = new_user_msg.get("content") if isinstance(new_user_msg, dict) else ""

    append_event(_cfg.runs_dir, session_id, {
        "event": "user_message",
        "role": "user",
        "content": new_user_content,
        "sampling": {
            "temperature": temperature, "top_p": top_p,
            "max_tokens": max_tokens, "enable_thinking": enable_thinking,
        },
    })

    port = lab.get("port") or _cfg.server.port
    base = f"http://{_cfg.server.host}:{port}"
    gen = stream_chat(base, messages, temperature, top_p, max_tokens,
                      enable_thinking=enable_thinking, session_id=session_id,
                      runs_dir=_cfg.runs_dir)
    response = sse_response(gen)
    response.headers["X-Session-Id"] = session_id
    return response


@lab_router.post("/api/lab/chat/agent")
async def api_lab_chat_agent(req: Request) -> JSONResponse:
    """Multi-round tool-call agent loop — NOT ported into the observatory yet.

    Returns 501; the original tool sandbox (bash/read/write/etc.) was not
    decoupled. Use /api/lab/chat for plain streaming chat.
    """
    return JSONResponse(
        {"ok": False, "error": "agent tool-call loop not ported yet (use /api/lab/chat)"},
        status_code=501,
    )


# ---------- presets + runs ----------

@lab_router.get("/api/lab/presets")
def api_lab_presets() -> dict:
    return load_presets()


@lab_router.post("/api/lab/runs/append")
async def api_lab_runs_append(req: Request) -> dict:
    body = await req.json()
    session_id = body.get("session_id")
    event = body.get("event")
    if not session_id or not isinstance(event, dict):
        raise HTTPException(400, "session_id (str) + event (object) required")
    try:
        check_session_id(session_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    append_event(_cfg.runs_dir, session_id, event)
    return {"ok": True}


@lab_router.get("/api/lab/runs")
def api_lab_runs() -> dict:
    return {"sessions": list_sessions(_cfg.runs_dir)}


@lab_router.get("/api/lab/runs/{session_id}")
def api_lab_run_detail(session_id: str) -> dict:
    try:
        return {"events": read_session(_cfg.runs_dir, session_id)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@lab_router.delete("/api/lab/runs/{session_id}")
def api_lab_run_delete(session_id: str) -> dict:
    try:
        deleted = delete_session(_cfg.runs_dir, session_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not deleted:
        raise HTTPException(404, f"session not found: {session_id}")
    for suffix in (".tools.jsonl", ".thinking.jsonl"):
        # Note: .meta.jsonl is handled by delete_session above.
        side = _cfg.runs_dir / f"{session_id}{suffix}"
        if side.exists():
            try:
                side.unlink()
            except OSError:
                pass
    return {"ok": True, "deleted": session_id}


@lab_router.get("/api/lab/runs/{session_id}/thinking")
def api_lab_run_thinking(session_id: str) -> dict:
    if not session_id or any(c in session_id for c in ("/", "\\", "..")):
        raise HTTPException(400, "invalid session_id")
    path = _cfg.runs_dir / f"{session_id}.thinking.jsonl"
    if not path.exists():
        return {"events": []}
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return {"events": rows}
