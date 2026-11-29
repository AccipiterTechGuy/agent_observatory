"""hermes_pane_tag.py — what a Hermes pane REALLY runs, as a short tag for the pane header + lists.

The + Hermes button spawns plain ``hermes`` (config.AGENT_ARGV — no ``-m``, no ``--yolo``), so the
model is whatever Hermes' own settings pick: ``model.default`` on ``model.provider`` in
``~/.hermes/config.yaml``, today ``strata-qwen38`` on ``local-llm`` (the llmr router, :8700). The
pane header used to read only ``hermes hermes``, easy to mistake for a cloud agent. This module
turns what we can SEE into one tag::

    hermes · LOCAL LLM · strata-qwen38            a local model, its route running
    hermes · LOCAL LLM · loading offload-…v41…    llmr is swapping to it / its route is not up yet
    hermes · LOCAL LLM · router down              local provider, but :8700 does not answer
    hermes · MiniMax-M3                           any other provider — never claimed as local

Sources, all READ-ONLY (this module never writes, spawns, or talks to Hermes):

  * the pane's SCREEN — Hermes' status footer names the active model or alias
    (``☤ local-qwen │ 16.8K/1M │ …``; older builds paint ``⚕``). The poller's screen sweep hands
    each Hermes screen to :func:`observe`, which keeps the last model seen, so ``/model …`` or the
    switch-model skill inside the pane moves the tag on the next sweep. Before the first footer
    the tag falls back to the config's spawn model.
  * ``~/.hermes/config.yaml`` — ``model.default``/``model.provider``, ``model_aliases`` (the
    status-line names: ``local-qwen`` → ``strata-qwen38``…), and which providers are LOCAL: a
    provider whose ``api``/``base_url`` is a loopback endpoint (same rule as the train's
    ``conveyor_engine.calibration.hermes_local``). This module never opens it: nothing under
    observatory/ may name an agent folder (Phase E), so ``/api/terminals`` reads it through
    ``hermes_local.read_config()`` (the existing reader, mtime-cached) and passes the dict in.
  * llmr's ``GET /api/status`` (``OBSERVATORY_LLMR_STATUS_URL``) — the active route (what the
    ``local``/``default`` alias really is), a ``pending`` switch, each route's ``state``/``title``.
    Sub-second timeout, a few seconds' cache: one request per window however many tabs poll.

The same screen sweep also notices Hermes' dangerous-command APPROVAL panel (:func:`is_approval`),
so the talk page can say "Hermes is waiting for your approval in the pane" and refuse to type into
it — Hermes' own settings decide approvals; the Observatory only points at a waiting prompt.

Pure stdlib; no filesystem reads or writes — safe inside
the startup self-check's scanned set.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, Optional
from urllib.parse import urlparse

LOCAL_LLM = "LOCAL LLM"
ROUTER_DOWN = "router down"
APPROVAL_NOTICE = "Hermes is waiting for your approval in the pane"

#: llmr router status endpoint; a test (or a moved router) points this elsewhere
LLMR_STATUS_URL_DEFAULT = "http://127.0.0.1:8700/api/status"
_ROUTER_TIMEOUT_S = 0.8
_ROUTER_TTL_S = 3.0

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}

# The status footer: a Hermes glyph, the model/alias, then ≥2 ``│``-separated segments
# (`` ☤ local-qwen │ 16.8K/1M pinned │ [░░░] 2% │ ◷ 67.2s …``). The model is ONE token, which keeps
# reply prose, the ``╭─ ⚕ Hermes ─╮`` box top and the ``⚕ ❯ msg=…`` input hint from matching.
_STATUS_RE = re.compile(r"^\s*[☤⚕✻✶✽✳✱•*]\s+(?P<model>[^\s│|]+)\s*│[^\n]*│")

# Hermes' dangerous-command approval panel (hermes_cli/cli_tui_mixin.py, English locale):
#   │ ⚠️  Dangerous Command │   (title row, cli.tui.approval_title)
#   │ ❯ 1. Allow once        │   (choices: Allow once / Allow for this session /
#   │   4. Deny              │    Add to permanent allowlist / Deny)
# BOTH the bordered title row and a bordered numbered choice row must be on the screen, so a
# reply that merely mentions "dangerous command" never reads as a waiting prompt.
_APPROVAL_TITLE_RE = re.compile(r"^\s*[│┃|]\s*⚠️?\s*Dangerous Command\b", re.MULTILINE)
_APPROVAL_CHOICE_RE = re.compile(
    r"^\s*[│┃|]\s*(?:❯\s*)?\d\.\s+(?:Allow once|Allow for this session|"
    r"Add to permanent allowlist|Deny)\b", re.MULTILINE)


# ---------------------------------------------------------------------------------------- screen

def parse_status_model(text: str) -> Optional[str]:
    """The model/alias named by the LAST Hermes status footer in ``text``, or None."""
    found = None
    for line in (text or "").splitlines():
        m = _STATUS_RE.match(line)
        if m:
            found = m.group("model")
    return found


def is_approval(text: str) -> bool:
    """True when Hermes' dangerous-command approval panel is on this screen."""
    t = text or ""
    return bool(_APPROVAL_TITLE_RE.search(t) and _APPROVAL_CHOICE_RE.search(t))


# pane_id -> {"status_model": str|None, "approval": bool, "at": epoch}
_seen: Dict[str, Dict[str, Any]] = {}
_seen_guard = threading.Lock()


def observe(pane_id: str, screen: str, now: Optional[float] = None) -> None:
    """Record what one sweep saw on a Hermes pane's screen.

    The model is STICKY: a screen without a footer (a modal covering it, a capture hiccup) keeps
    the last model seen. The approval flag is not — it is true only while the panel is painted."""
    if not pane_id:
        return
    model = parse_status_model(screen)
    with _seen_guard:
        rec = _seen.setdefault(str(pane_id), {"status_model": None, "approval": False, "at": 0.0})
        if model:
            rec["status_model"] = model
        rec["approval"] = is_approval(screen)
        rec["at"] = time.time() if now is None else now


def seen(pane_id: str) -> Dict[str, Any]:
    with _seen_guard:
        return dict(_seen.get(str(pane_id)) or {"status_model": None, "approval": False, "at": 0.0})


def prune(live_ids: Iterable[str]) -> None:
    keep = {str(i) for i in live_ids}
    with _seen_guard:
        for key in [k for k in _seen if k not in keep]:
            _seen.pop(key, None)


# ---------------------------------------------------------------------------------------- config

def _is_loopback(url: str) -> bool:
    try:
        return (urlparse(str(url)).hostname or "") in _LOOPBACK
    except ValueError:
        return False


def parse_config(data: Any) -> Dict[str, Any]:
    """The parts of a Hermes config that decide the tag (pure; tests feed it dicts)."""
    data = data if isinstance(data, dict) else {}
    model = data.get("model") if isinstance(data.get("model"), dict) else {}
    providers = data.get("providers") if isinstance(data.get("providers"), dict) else {}
    local: set = set()
    local_models: Dict[str, str] = {}   # model name listed under a local provider -> provider
    for name, spec in providers.items():
        if not isinstance(spec, dict):
            continue
        if _is_loopback(spec.get("api") or spec.get("base_url") or ""):
            local.add(str(name))
            models = spec.get("models")
            for m in (models if isinstance(models, (dict, list)) else []):
                local_models[str(m)] = str(name)
    default_provider = str(model.get("provider") or "")
    # model.base_url names the default provider's endpoint even when providers{} lacks an entry
    if default_provider and _is_loopback(model.get("base_url") or ""):
        local.add(default_provider)
    aliases: Dict[str, Dict[str, str]] = {}
    raw_aliases = data.get("model_aliases") if isinstance(data.get("model_aliases"), dict) else {}
    for alias, spec in raw_aliases.items():
        if isinstance(spec, dict) and spec.get("model"):
            aliases[str(alias)] = {"model": str(spec.get("model")),
                                   "provider": str(spec.get("provider") or "")}
    return {"default_model": str(model.get("default") or ""), "default_provider": default_provider,
            "local_providers": local, "local_models": local_models, "aliases": aliases}


# ---------------------------------------------------------------------------------------- router

_router_cache: Dict[str, Any] = {"until": 0.0, "url": None, "value": None}
_router_guard = threading.Lock()


def _router_url() -> str:
    return os.environ.get("OBSERVATORY_LLMR_STATUS_URL", LLMR_STATUS_URL_DEFAULT)


def router_status() -> Optional[dict]:
    """llmr's ``/api/status`` (cached a few seconds), or None when the router does not answer."""
    url = _router_url()
    now = time.monotonic()
    with _router_guard:
        if _router_cache["url"] == url and _router_cache["until"] > now:
            return _router_cache["value"]
    value: Optional[dict] = None
    if url:
        try:
            with urllib.request.urlopen(url, timeout=_ROUTER_TIMEOUT_S) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            value = body if isinstance(body, dict) else None
        except (urllib.error.URLError, OSError, ValueError):
            value = None
        except Exception:  # noqa: BLE001 — a status read must never break the pane list
            value = None
    with _router_guard:
        _router_cache.update(until=time.monotonic() + _ROUTER_TTL_S, url=url, value=value)
    return value


def _route(router: dict, name: str) -> Optional[dict]:
    """The router route whose id is ``name`` (or that lists it as an alias)."""
    routes = [r for r in (router.get("routes") or []) if isinstance(r, dict)]
    for r in routes:
        if r.get("id") == name:
            return r
    for r in routes:
        if name in (r.get("aliases") or []):
            return r
    return None


# ---------------------------------------------------------------------------------------- the tag

_DEFAULT_NAMES = {"default", ""}
# llmr route states (router/llmrouter State). Not up YET: the router starts it on the next request
# that names it (auto_switch) or is starting it now → "loading <model>…". Broken: it will not come
# up by itself → the state is shown instead, never a "loading" that never ends.
_NOT_UP_YET = {"starting", "stopped"}
_BROKEN = {"failed", "unhealthy", "model_missing", "not_installed"}


def resolve(status_model: Optional[str], cfg: Dict[str, Any], router: Optional[dict],
            *, router_known: bool = True) -> Optional[Dict[str, Any]]:
    """The tag for a Hermes pane whose footer shows ``status_model`` (None = no footer yet).

    ``router`` is llmr's status (None = down); ``router_known=False`` means it was not fetched
    (no local model in play). Returns None when nothing at all is known (no footer, no config):
    the header then keeps its plain look rather than guessing."""
    shown = (status_model or "").strip()
    if shown and shown in cfg["aliases"]:
        model, provider = cfg["aliases"][shown]["model"], cfg["aliases"][shown]["provider"]
    elif shown:
        model = shown
        if shown == cfg["default_model"]:
            provider = cfg["default_provider"]
        else:
            provider = cfg["local_models"].get(shown, "")
    else:
        model, provider = cfg["default_model"], cfg["default_provider"]
        if not model:
            return None
    out: Dict[str, Any] = {"shown": shown or None, "model": model, "provider": provider or None,
                           "local": provider in cfg["local_providers"], "loading": False,
                           "router": None, "title": None, "route_state": None}
    if not out["local"]:
        # Any other provider (or a footer name no local provider lists): the model, never "local".
        out["tag"] = model
        out["label"] = "hermes · " + model
        return out
    if not router_known:
        router = None
    if router is None:
        out["router"] = "down"
        out["tag"] = LOCAL_LLM + " · " + ROUTER_DOWN
        out["label"] = "hermes · " + out["tag"]
        return out
    out["router"] = "up"
    pending = str(router.get("pending") or "")
    if model in _DEFAULT_NAMES:
        # `local` → `default`: whatever llmr serves right now — or is switching to.
        real = pending or str(router.get("active") or "")
        loading = bool(pending)
    else:
        real = model
        loading = False
    route = _route(router, real) if real else None
    broken = ""
    if route is not None:
        real = str(route.get("id") or real)
        out["title"] = route.get("title") or None
        state = str(route.get("state") or "")
        if pending and pending == real:
            loading = True
        if route.get("pending") or state in _NOT_UP_YET:
            loading = True
        elif state in _BROKEN and not loading:
            broken = state.replace("_", " ")
    elif pending and pending == real:
        loading = True
    real = real or model
    out["model"] = real
    out["loading"] = loading
    out["route_state"] = str(route.get("state") or "") if route is not None else None
    if loading:
        out["tag"] = LOCAL_LLM + " · loading " + real + "…"
    elif broken:
        out["tag"] = LOCAL_LLM + " · " + real + " · " + broken
    else:
        out["tag"] = LOCAL_LLM + " · " + real
    out["label"] = "hermes · " + out["tag"]
    return out


def pane_tag(pane_id: str, config_data: Any) -> Optional[Dict[str, Any]]:
    """The live tag for one Hermes pane: its last-seen footer + the Hermes config (the raw dict,
    read by the caller) + — only if the model is local — llmr's status."""
    cfg = parse_config(config_data)
    rec = seen(pane_id)
    first = resolve(rec.get("status_model"), cfg, None, router_known=False)
    if first is None or not first["local"]:
        return first
    return resolve(rec.get("status_model"), cfg, router_status())
