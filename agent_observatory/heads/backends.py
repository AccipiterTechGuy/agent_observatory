"""Local inference backends for the second (local-LLM) head.

Two DIFFERENT installed services can answer for that head and they are not the
same thing:

  * the local model router (llmr, `router_base`, OpenAI-compatible
    `POST {base}/v1/chat/completions`) — this is what actually runs the already
    installed local model on this host; `/v1/models` reports each route's real
    `llmr_state` (`running` / `stopped` / `model_missing`) and which one is
    active;
  * the Observatory Lab bake (`observatory_base`): `POST /api/heads/lab/chat`
    (SSE, = /api/holy/chat) with `GET /api/heads/lab` (= /api/lab/ping) as the
    engine truth.

At d71da0b the desktop local head only knew the Lab path, so with
`lab ready:false` it refused to answer even though the router was healthy and a
local model was running (card §3). This module factors the shared service
adapter: one event protocol for both backends, explicit selection, and ACTUAL
backend/model/readiness truth — a failure is reported, never silently
substituted with another provider, another model, or a cloud call.

Event protocol (dicts yielded by `stream_local_chat`):
    {"type": "meta", "backend", "model", "requested", "session_id"}
    {"type": "delta", "text"}            # assistant prose — speakable
    {"type": "reason", "text"}           # chain-of-thought/reasoning — display
                                         # only, never spoken, never a reply
    {"type": "progress", "text", "phase"}# provider commentary / tool note
    {"type": "tool_call", "name", "args"}
    {"type": "error", "message", "code"}
    {"type": "done", "text", "finish_reason", "model"}
"""
from __future__ import annotations

import codecs
import json
import logging
import urllib.error
import urllib.request
from urllib.parse import urljoin

from .session import LAB, LAB_CHAT

log = logging.getLogger("heads.backends")

BACKENDS = ("auto", "router", "lab")
BACKEND_LABELS = {
    "auto": "Automatic (installed router first)",
    "router": "Local model router (llmr)",
    "lab": "Observatory Lab bake (/api/heads/lab/chat)",
}


# --------------------------------------------------------------------- http
def _get_json(url: str, timeout: float = 6.0):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-store"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "{}")


def _sse_lines(resp):
    """Yield decoded `data:` payloads of an SSE stream (comment/keep-alive
    lines ignored). Handles both the Lab's `event:`-less frames and the
    router's OpenAI-style chunks ending in `[DONE]`."""
    buf = ""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        chunk = resp.read(4096)
        if not chunk:
            break
        buf += decoder.decode(chunk)
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            line = line.rstrip("\r")
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                yield line[5:].strip()


# --------------------------------------------------------------- discovery
def router_models(base: str, timeout: float = 6.0) -> dict:
    """Truth about the local router: which models/routes exist and which one is
    actually RUNNING right now. `model_missing`/`stopped` routes are listed but
    never offered as if they were available."""
    out = {"ok": False, "error": "", "models": [], "running": [],
           "active": "", "health": {}}
    if not base:
        out["error"] = "no router_base configured"
        return out
    url = base.rstrip("/") + "/v1/models"
    try:
        status, d = _get_json(url, timeout=timeout)
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
        return out
    if status != 200:
        out["error"] = f"http {status}"
        return out
    models = []
    for m in d.get("data") or []:
        mid = str(m.get("id") or "")
        state = str(m.get("llmr_state") or ("active-alias" if mid == "default"
                                            else "route"))
        models.append({"id": mid, "state": state,
                       "title": str(m.get("title") or ""),
                       "route": str(m.get("llmr_route") or m.get("llmr_target") or ""),
                       "owned_by": str(m.get("owned_by") or "")})
    out["models"] = models
    out["running"] = [m["id"] for m in models if m["state"] == "running"]
    alias = next((m for m in models if m["id"] == "default"), None)
    out["active"] = (alias or {}).get("route", "")
    # /healthz tells us the router itself is alive (a running route is the model)
    try:
        hs, hd = _get_json(base.rstrip("/") + "/healthz", timeout=3.0)
        out["health"] = {"status": hs, **({k: hd[k] for k in ("ok", "version")
                                           if k in hd})}
    except Exception as e:
        out["health"] = {"status": 0, "error": str(e)}
    out["ok"] = True
    return out


def lab_ping(observatory_base: str, timeout: float = 5.0) -> dict:
    out = {"ok": False, "status": 0, "running": False, "ready": False,
           "model": "", "error": ""}
    try:
        status, d = _get_json(observatory_base.rstrip("/") + LAB,
                              timeout=timeout)
        out.update({"ok": True, "status": status,
                    "running": bool(d.get("running")),
                    "ready": bool(d.get("ready")),
                    "model": str(d.get("model") or "")})
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def _router_model_selection(models: list[dict], wanted: str):
    """Resolve a selected router id/alias to one canonical advertised row.

    Router listings commonly put aliases such as ``default`` or ``xolotl``
    before the canonical model row.  Matching a requested id against every
    row's route first can therefore turn a valid exact id into an alias. Exact
    ids win; route/title aliases are considered only after that, and aliases
    are followed to a unique canonical route so readiness comes from the
    actual model row.
    """
    wanted = str(wanted or "").strip()
    rows = [m for m in (models or []) if isinstance(m, dict)]
    if not wanted:
        return None, "empty model selection"

    def is_alias(m):
        # The router represents aliases both as active-alias (for its current
        # default) and as route rows (for named routes such as ``xolotl``).
        return str(m.get("state") or "") in {"active-alias", "route"}

    def choose(rows_for_target):
        # An advertised canonical row is the authority for running/stopped
        # state; never let an alias shadow it.
        canonical = [m for m in rows_for_target if not is_alias(m)]
        candidates = canonical or rows_for_target
        running = [m for m in candidates
                   if str(m.get("state") or "") == "running"]
        if len(running) == 1:
            return running[0], ""
        if len(running) > 1:
            return None, "selection matches multiple running router models"
        if len(candidates) == 1:
            return candidates[0], ""
        if candidates:
            return None, "selection matches multiple router models"
        return None, ""

    def follow_alias(alias):
        target = str(alias.get("route") or "").strip()
        if not target:
            return None, f"router alias {alias.get('id') or wanted} has no canonical route"
        exact_target = [m for m in rows if m.get("id") == target and not is_alias(m)]
        candidates = exact_target or [
            m for m in rows if not is_alias(m) and m.get("route") == target]
        found, why = choose(candidates)
        if found:
            return found, ""
        return None, (why or f"router alias {alias.get('id') or wanted} route "
                      f"{target!r} has no canonical model row")

    exact = next((m for m in rows if str(m.get("id") or "") == wanted), None)
    if exact is not None:
        return follow_alias(exact) if is_alias(exact) else (exact, "")

    route_rows = [m for m in rows if str(m.get("route") or "") == wanted]
    if route_rows:
        found, why = choose(route_rows)
        if found:
            return follow_alias(found) if is_alias(found) else (found, "")
        return None, why

    title_rows = [m for m in rows if str(m.get("title") or "") == wanted]
    if title_rows:
        found, why = choose(title_rows)
        if found:
            return follow_alias(found) if is_alias(found) else (found, "")
        return None, why
    return None, ""


def resolve(router_base: str = "", observatory_base: str = "",
            local: dict | None = None, want_backend: str = "",
            want_model: str = "") -> dict:
    """Decide the ACTUAL backend + model for this local head, honestly.

    Never falls back to a cloud provider and never invents readiness: the
    returned dict carries `backend`, `model` (id to send), `display` (what the
    operator sees), `ready`, plus the per-backend truth that justified it."""
    local = local or {}
    want_backend = (want_backend or local.get("backend") or "auto")
    # an explicit argument overrides the saved choice; the SAVED choice must be
    # honoured when the caller passes nothing (the Station model picker writes
    # cfg["local"]["model"] and calls with model="")
    want_model = ((want_model if want_model not in (None, "") else "")
                  or str(local.get("model") or ""))
    want_model = want_model.strip()
    router_base = router_base or local.get("router_base") or ""
    obs_base = observatory_base or local.get("observatory_base") or ""
    info = {"backend": "", "model": "", "display": "", "ready": False,
            "requested_backend": want_backend, "requested_model": want_model,
            "router": {}, "lab": {}, "reason": ""}

    r = router_models(router_base) if want_backend in ("auto", "router") else None
    l = lab_ping(obs_base) if want_backend in ("auto", "lab") else None
    rinfo, linfo = (r or {}), (l or {})
    info["router"], info["lab"] = rinfo, linfo

    if want_backend == "router":
        info["backend"] = "router"
        if not rinfo.get("ok"):
            info["reason"] = ("router unreachable: "
                              + str(rinfo.get("error") or "no answer"))
            info["display"] = f"local router ({router_base}) — {info['reason']}"
            return info
        running = rinfo.get("running") or []
        if want_model and want_model not in ("default", ""):
            match, match_error = _router_model_selection(
                rinfo.get("models") or [], want_model)
            if match is None:
                info["reason"] = (match_error or
                                   f"{want_model} is not a model this router advertises")
                state_label = "unavailable" if match_error else "unknown model"
                info["display"] = f"router: {want_model} — {state_label}"
                return info
            if match["state"] != "running":
                info["reason"] = (f"{match['id']} is {match['state']} — start it with "
                                  f"`llmr use {match['id']}` (not done automatically)")
                info["display"] = f"router: {match['id']} ({match['state']})"
                return info
            info["model"] = match["id"]
            info["display"] = (f"router · {match['id']}"
                               + (f" · {match['title']}" if match['title'] else ""))
        else:
            if not running:
                info["reason"] = "no local model is running on the router right now"
                info["display"] = (f"router reachable · {len(rinfo.get('models') or [])}"
                                   " routes · none running")
                return info
            info["model"] = want_model or "default"     # 'default' = active route
            active = rinfo.get("active") or (running[0] if running else "")
            act, _why = _router_model_selection(rinfo.get("models") or [], active)
            title = (act or {}).get("title") or ""
            active_name = (act or {}).get("id") or active
            info["display"] = (f"router · {active_name}"
                               + (f" · {title}" if title else "")
                               + (" (active route)" if info["model"] == "default" else ""))
        info["ready"] = True
        info["display"] = info["display"] or "router"
        return info

    if want_backend == "lab":
        info["backend"] = "lab"
        if not linfo.get("ok") or not linfo.get("ready"):
            info["reason"] = ("lab not ready"
                              + (f": {linfo.get('error')}" if linfo.get("error") else ""))
            info["display"] = (f"Lab bake — not running "
                               f"({linfo.get('status') or 'no answer'})")
            return info
        info["model"] = linfo.get("model") or ""
        info["display"] = f"Lab bake · {info['model'] or 'model'}"
        info["ready"] = True
        return info

    # auto: the installed router first (it is what serves local models here),
    # the Lab bake second. Both are LOCAL; nothing cloud-side is ever tried.
    # A saved model selection narrows auto to that exact router route. Falling
    # back to the active route or Lab would silently replace the operator's
    # selection, so missing/stopped/unknown selections fail with the observed
    # router state instead.
    if want_model and want_model != "default":
        info["backend"] = "router"
        if not rinfo.get("ok"):
            info["reason"] = (f"selected model {want_model!r} cannot be verified: "
                              + str(rinfo.get("error") or "router unavailable"))
            info["display"] = f"router · {want_model} — unavailable"
            return info
        match, match_error = _router_model_selection(
            rinfo.get("models") or [], want_model)
        if match is None:
            info["reason"] = (match_error or
                              f"{want_model} is not a model this router advertises")
            state_label = "unavailable" if match_error else "unknown model"
            info["display"] = f"router · {want_model} — {state_label}"
            return info
        if match.get("state") != "running":
            state = str(match.get("state") or "unavailable")
            info["reason"] = (f"{match.get('id') or want_model} is {state} — select a "
                              "running model; this app will not start or switch models")
            info["display"] = f"router · {match.get('id') or want_model} ({state})"
            return info
        info.update({"model": str(match["id"]), "ready": True,
                     "display": f"auto → router · {match['id']} (selected)"})
        return info
    if rinfo.get("ok") and rinfo.get("running"):
        active = rinfo.get("active") or rinfo["running"][0]
        info.update({"backend": "router", "model": "default", "ready": True,
                     "display": f"auto → router · {active} "
                                f"(running: {', '.join(rinfo['running'])})"})
        return info
    if linfo.get("ok") and linfo.get("ready"):
        info.update({"backend": "lab", "model": linfo.get("model") or "",
                     "ready": True,
                     "display": f"auto → Lab bake · {linfo.get('model') or 'model'}"})
        return info
    why = []
    if r is not None:
        why.append("router: " + str(rinfo.get("error") or "no running local model"))
    if l is not None:
        why.append("lab: " + str(linfo.get("error") or f"ready={linfo.get('ready')}"))
    info["reason"] = " · ".join(why) or "no local backend available"
    info["display"] = f"no local model available ({info['reason']})"
    return info


# ------------------------------------------------------------------- streams
def _router_stream(base: str, model: str, messages: list[dict],
                   timeout: float, max_tokens: int, temperature: float):
    url = base.rstrip("/") + "/v1/chat/completions"
    payload = {"model": model or "default", "messages": messages,
               "stream": True, "max_tokens": int(max_tokens),
               "temperature": float(temperature)}
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "text/event-stream"}, method="POST")
    actual = ""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for data in _sse_lines(resp):
                if data == "[DONE]":
                    break
                try:
                    d = json.loads(data)
                except Exception:
                    continue
                if d.get("model") and not actual:
                    actual = str(d["model"])
                    yield {"type": "meta", "backend": "router",
                           "model": actual, "requested": model,
                           "session_id": str(d.get("id") or "")}
                for ch in d.get("choices") or []:
                    delta = ch.get("delta") or {}
                    if delta.get("content"):
                        yield {"type": "delta", "text": str(delta["content"])}
                    if delta.get("reasoning_content"):
                        yield {"type": "reason", "text": str(delta["reasoning_content"])}
                    if ch.get("finish_reason"):
                        yield {"type": "done", "text": "",
                               "finish_reason": str(ch["finish_reason"]),
                               "model": actual}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            raw = e.read().decode()[:400]
            detail = str(json.loads(raw).get("error") or raw)
        except Exception:
            detail = ""
        yield {"type": "error", "code": f"http {e.code}",
               "message": detail or f"router refused ({e.code})"}
    except Exception as e:
        yield {"type": "error", "code": type(e).__name__, "message": str(e)}


def _lab_stream(base: str, messages: list[dict], timeout: float,
                session_id: str = ""):
    url = base.rstrip("/") + LAB_CHAT
    payload = {"messages": messages}
    if session_id:
        payload["session_id"] = session_id
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "text/event-stream"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            sid = resp.headers.get("X-Session-Id") or ""
            if sid:
                yield {"type": "meta", "backend": "lab", "model": "",
                       "requested": "", "session_id": sid}
            for data in _sse_lines(resp):
                try:
                    ev = json.loads(data)
                except Exception:
                    continue
                t = ev.get("type")
                if t == "delta":
                    yield {"type": "delta", "text": str(ev.get("content") or "")}
                elif t == "tool_call":
                    yield {"type": "tool_call", "name": str(ev.get("name") or ""),
                           "args": ev.get("args") or ""}
                elif t == "error":
                    yield {"type": "error", "code": "lab-error",
                           "message": str(ev.get("message") or "baker error")}
                elif t == "head":
                    ph = ev.get("phase")
                    if ph in ("thinking", "working"):
                        yield {"type": "progress", "text": "", "phase": ph}
                elif t == "done":
                    yield {"type": "done", "text": "", "finish_reason": "stop",
                           "model": ""}
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = str(json.loads(e.read().decode()).get("detail", ""))
        except Exception:
            pass
        yield {"type": "error", "code": f"http {e.code}",
               "message": detail or f"lab chat refused ({e.code}) — "
                                    "start a model from the Lab first"}
    except Exception as e:
        yield {"type": "error", "code": type(e).__name__, "message": str(e)}


def stream_local_chat(messages: list[dict], router_base: str = "",
                      observatory_base: str = "", local: dict | None = None,
                      backend: str = "", model: str = "",
                      timeout: float = 180.0, session_id: str = ""):
    """Generator over the event protocol. The backend/model chosen is the one
    actually queried; an unavailable selection yields an `error` event instead
    of a silent substitute (card §3). The FIRST event is always
    {"type": "route", ...} carrying the resolution truth (ready or why not)."""
    local = local or {}
    info = resolve(router_base=router_base, observatory_base=observatory_base,
                   local=local, want_backend=backend, want_model=model)
    yield {"type": "route", **info}
    if not info["ready"]:
        return
    max_tokens = int(local.get("max_tokens") or 512)
    temp_raw = local.get("temperature")
    temperature = float(temp_raw) if temp_raw is not None else 0.6
    if info["backend"] == "router":
        for ev in _router_stream(router_base, info["model"], messages,
                                 timeout, max_tokens, temperature):
            if ev.get("type") == "meta":
                ev.setdefault("requested", info["model"])
                if not ev.get("model"):
                    ev["model"] = info["model"]
            yield ev
    elif info["backend"] == "lab":
        for ev in _lab_stream(observatory_base, messages, timeout, session_id):
            yield ev
    else:                                   # unreachable unless resolve() changes
        yield {"type": "error", "code": "no-backend",
               "message": info["reason"] or "no local backend configured"}
