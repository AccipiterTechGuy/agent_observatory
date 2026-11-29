"""Model-server lifecycle for the LLM Lab — tracked subprocess, no systemd.

start_lab(model_id):  Popen the registry row's engine — llama-server (GGUF, the default) or
                      ``vllm serve`` (a row with ``engine: vllm``) — after a free-VRAM check;
                      wait for /v1/models to answer.
stop_lab():           terminate (then kill) the tracked child.
switch_lab(model_id): stop current + start new (no HOLD check).

There is NO cook gating: the only preconditions are enough free GPU VRAM
(model.vram_mib + headroom) and the lab port being free.

A module-level singleton tracks the running child (pid, model_id, port,
log file) so status survives across requests within one server process. A
restart of the parent observatory loses the handle but lab_state() still
detects a live server by probing /v1/models on the configured port.

Both engines speak the same OpenAI API on the Lab port. A vLLM server is named after the
registry id (``--served-model-name``) and runs with model-name validation off (see _VLLM_ENV), so
callers that send another name — the Lab chat's "llm-lab", a local-agent label, the claude
harness's model names — are served the same as by llama-server. vLLM streams thinking as
``reasoning`` where llama-server says ``reasoning_content``; the readers accept both.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import psutil
import yaml

from observatory.platform import make_process_tree, make_shared_reader, pid_alive

from .config import LabConfig, LAB_ROOT, REGISTRY_PATH, RUNS_DIR


# ---------------------------------------------------------------------------
# Running-process state (singleton within one parent process).
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()
_proc: subprocess.Popen | None = None
_proc_meta: dict[str, Any] = {}  # {model_id, port, pid, log_path, started_at}

# Stream stop signalling (so stop_lab can end in-flight chats cleanly).
_active_streams: set[str] = set()
_stopped_streams: set[str] = set()

# /props capability cache (lazy, primed on ready).
_cached_props: dict[str, Any] | None = None
_cached_props_model_id: str | None = None
_cached_props_attempted = False

_LOG_DIR = LAB_ROOT / "runs" / "_server_logs"

#: Engines a registry row may name (``engine:``); a row without one is llama.cpp.
ENGINES = ("llamacpp", "vllm")

#: Environment every vLLM child gets (a row's config ``vllm_env`` adds to / overrides it):
#: no usage telemetry, serve from the local Hugging Face cache only, and vLLM's own sampler —
#: FlashInfer's sampler JIT-compiles CUDA and needs an nvcc >= 12.8 (measured 2026-10-26: this
#: box's system CUDA is 12.0 and the compile fails at start).
#:
#: VLLM_SKIP_MODEL_NAME_VALIDATION: vLLM 404s a request whose ``model`` is not its served name;
#: llama-server ignores the name. The Lab chat and HoloChat send "llm-lab", a local-agent variant
#: sends its label, and the claude harness sends Claude Code's own model names through LiteLLM —
#: so without this every one of them fails. With it vLLM serves whatever name arrives, exactly as
#: llama-server always has.
_VLLM_ENV = {
    "VLLM_NO_USAGE_STATS": "1",
    "DO_NOT_TRACK": "1",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "HF_HUB_OFFLINE": "1",
    "HF_HUB_DISABLE_UPDATE_CHECK": "1",
    "FLASHINFER_NO_DOWNLOAD": "1",
    "VLLM_USE_FLASHINFER_SAMPLER": "0",
    "VLLM_SKIP_MODEL_NAME_VALIDATION": "1",
}


# ---------------------------------------------------------------------------
# stream registry (used by chat.py)
# ---------------------------------------------------------------------------

def register_stream(session_id: str) -> None:
    if session_id:
        _active_streams.add(session_id)


def unregister_stream(session_id: str) -> None:
    _active_streams.discard(session_id)
    _stopped_streams.discard(session_id)


def is_stream_stopped(session_id: str) -> bool:
    return session_id in _stopped_streams


def active_stream_count() -> int:
    return len(_active_streams)


def _mark_all_streams_stopped() -> None:
    _stopped_streams.update(_active_streams)


# ---------------------------------------------------------------------------
# /props capability cache
# ---------------------------------------------------------------------------

def cache_props(host: str, port: int, model_id: str | None, row: dict[str, Any] | None = None) -> None:
    """Cache the server's capabilities. llama-server reports them at ``/props``; vLLM has no
    such endpoint, so a vLLM row's own ``supports_tools`` is cached in the same shape."""
    global _cached_props, _cached_props_model_id, _cached_props_attempted
    _cached_props_attempted = True
    if row is not None and engine_of(row) == "vllm":
        _cached_props = {"engine": "vllm",
                         "chat_template_caps": {"supports_tools": bool(row.get("supports_tools"))}}
        _cached_props_model_id = model_id
        return
    try:
        with httpx.Client(timeout=5.0) as cli:
            r = cli.get(f"http://{host}:{port}/props")
            r.raise_for_status()
            _cached_props = r.json()
            _cached_props_model_id = model_id
    except httpx.HTTPError:
        _cached_props = None
        _cached_props_model_id = None


def clear_props() -> None:
    global _cached_props, _cached_props_model_id, _cached_props_attempted
    _cached_props = None
    _cached_props_model_id = None
    _cached_props_attempted = False


def cached_props() -> dict[str, Any] | None:
    return _cached_props


def cached_tools_supported() -> bool | None:
    if not _cached_props:
        return None
    caps = _cached_props.get("chat_template_caps") or {}
    val = caps.get("supports_tools")
    return bool(val) if val is not None else None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Probe:
    """The RESULT of one readiness probe — ``ok`` plus WHY it was not ok.

    ``_http_ready`` used to collapse every outcome to a bare ``False``: "connection refused"
    (server not up yet), "HTTP 503" (up but still loading the model) and "read timeout"
    (wedged) were indistinguishable, so a start that timed out could only ever be reported as
    "did not become ready" with no clue which of those it was. This carries the reason.

    Falsy when not ready, so every legacy ``if _http_ready(url):`` call site keeps its exact
    behaviour. Callers that put the value in a JSON payload must still coerce with ``bool()`` —
    the payload contract is a real boolean (``llm_lab/router.py`` serialises ``lab_state()``).
    """
    ok: bool
    status: int | None = None
    error: str = ""

    def __bool__(self) -> bool:
        return self.ok

    @property
    def reason(self) -> str:
        """One short human line for a log or an error payload."""
        if self.ok:
            return "ready"
        if self.status is not None:
            return f"HTTP {self.status}"
        return self.error or "unreachable"


def _http_ready(url: str, timeout_s: float = 2.0) -> Probe:
    """Probe ``url`` once. Truthy iff it answered 200 (see :class:`Probe`)."""
    try:
        with httpx.Client(timeout=timeout_s) as cli:
            code = cli.get(url).status_code
        return Probe(ok=code == 200, status=code)
    except httpx.HTTPError as exc:
        return Probe(ok=False, error=f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__)


def _wait_ready(url: str, timeout_s: int) -> Probe:
    """Poll until ready, the child dies, or the deadline passes.

    Returns the LAST :class:`Probe` (falsy on failure), so the caller can say WHY the wait
    ended instead of only that it did."""
    last = Probe(ok=False, error="never probed")
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        # If our child died while booting, stop waiting.
        with _LOCK:
            p = _proc
        if p is not None and p.poll() is not None:
            return Probe(ok=False, error="child exited while booting")
        last = _http_ready(url)
        if last:
            return last
        time.sleep(1.5)
    return Probe(ok=False, error=f"timed out after {timeout_s}s (last: {last.reason})")


def _vram_free_mib() -> int:
    """Approximate free VRAM in MiB; -1 on failure."""
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            text=True, timeout=5,
         encoding="utf-8")
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


def _vram_total_mib() -> int:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=5,
         encoding="utf-8")
        return int(out.strip().splitlines()[0])
    except Exception:
        return -1


def _registry_rows() -> list[dict[str, Any]]:
    # share-delete read on Windows: the settings save replaces this file while it is polled
    data = yaml.safe_load(make_shared_reader().read_text(REGISTRY_PATH, encoding="utf-8")) or {}
    return data.get("models") or []


def _find_row(model_id: str) -> dict[str, Any] | None:
    for m in _registry_rows():
        if m.get("id") == model_id:
            return m
    return None


def _default_model_id() -> str | None:
    rows = _registry_rows()
    for m in rows:
        if m.get("is_default"):
            return m.get("id")
    return rows[0].get("id") if rows else None


def _err(error: str, **fields: Any) -> dict[str, Any]:
    return {"ok": False, "error": error, **fields}


# Ports of OTHER known large-model servers (not the Lab's own :8090): the
# manual gemma on :8091 and the agent stack on :8101. Starting the Lab while
# any of these is up stacks a 2nd large model and overcommits VRAM even when
# the headroom check passes — and this check is nvidia-smi-independent, whose
# breakage silently disables the VRAM gate (free=-1). One model at a time.
_OTHER_MODEL_PORTS = (8091, 8101)


def _port_listening(host: str, port: int, timeout: float = 0.5) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def other_model_servers(cfg: LabConfig) -> list[int]:
    """Listening large-model ports other than the Lab's own."""
    return [p for p in _OTHER_MODEL_PORTS
            if p != cfg.server.port and _port_listening(cfg.server.host, p)]


# ---------------------------------------------------------------------------
# process detection / liveness
# ---------------------------------------------------------------------------

def _pid_alive(pid: int) -> bool:
    # NOT os.kill(pid, 0): on Windows signal 0 is TerminateProcess, so the probe kills it.
    return pid_alive(pid)


def lab_state(cfg: LabConfig) -> dict[str, Any]:
    """Report the running lab server, instance-aware.

    Prefers the tracked child's metadata; falls back to probing the
    configured port so a parent restart still surfaces a live server.
    """
    global _cached_props_attempted
    with _LOCK:
        p = _proc
        meta = dict(_proc_meta)

    port = meta.get("port") or cfg.server.port
    url = f"http://{cfg.server.host}:{port}/v1/models"
    running = False
    model_id = meta.get("model_id")
    pid = meta.get("pid")

    if p is not None and p.poll() is None:
        running = True
    else:
        # The tracked child is gone (crashed / OOM-killed / exited on its own) or there never
        # was one: its cached id/pid describe a dead process and must not be reported as the
        # active model (LAB-11). An external server on the port is still surfaced below.
        if p is not None:
            model_id = None
            pid = None
    if not running and _http_ready(url):
        # Something is serving on the port even though we lost the handle.
        running = True
        if model_id is None:
            model_id = "(external)"

    # ``bool()`` is load-bearing: this value is serialised as ``ready`` by llm_lab/router.py,
    # and the payload contract is a real JSON boolean, not a Probe.
    ready = bool(running and _http_ready(url))

    if ready and not _cached_props_attempted:
        # The tracked engine (start_lab recorded it) — never a registry read on this poll path.
        cache_props(cfg.server.host, port, model_id,
                    {"engine": meta["engine"], "supports_tools": meta.get("supports_tools")}
                    if meta.get("engine") == "vllm" else None)

    return {
        "running": running,
        "ready": ready,
        "model_id": model_id,
        "pid": pid,
        "port": port,
    }


def loaded_model_id(cfg: LabConfig, state: dict[str, Any] | None = None) -> str | None:
    """The model the llama-server currently has loaded — for the claude harness.

    Prefers the lab's tracked registry id; if the server is EXTERNAL (we lost the
    handle, model_id == "(external)") or the id is unknown, asks the server itself
    (/v1/models) for the real loaded model — same source as local_llm/claude_local.sh.
    Returns None when nothing is serving / not ready. Pass a precomputed ``state``
    (from ``lab_state``) to avoid a second probe. Cheap: only the external/unknown
    branch makes the extra localhost call.
    """
    state = state if state is not None else lab_state(cfg)
    if not state.get("ready"):
        return None
    mid = state.get("model_id")
    if mid and mid != "(external)":
        return mid
    port = state.get("port") or cfg.server.port
    url = f"http://{cfg.server.host}:{port}/v1/models"
    try:
        r = httpx.get(url, timeout=3.0)
        r.raise_for_status()
        data = (r.json() or {}).get("data") or []
        if data and isinstance(data[0], dict):
            return data[0].get("id") or None
    except Exception:
        return None
    return None


def status(cfg: LabConfig) -> dict[str, Any]:
    lab = lab_state(cfg)
    return {
        "lab": lab,
        "vram_free_mib": _vram_free_mib(),
        "vram_total_mib": _vram_total_mib(),
    }


# ---------------------------------------------------------------------------
# thinking (reasoning) toggle
# ---------------------------------------------------------------------------
# False => launch llama-server with --chat-template-kwargs {"enable_thinking": false} so EVERY
# request defaults to a direct (non-reasoning) answer — including the claude harness that HoloChat
# talks to through LiteLLM. A per-request flag can't reach that path, so changing it RELAUNCHES the
# model. Persisted (the operator restarts the observatory UI often) so the UI never drifts from the
# flag the live server was actually launched with.
_THINKING_STATE_FILE = _LOG_DIR.parent / "thinking_state.json"


def _load_thinking() -> bool:
    try:
        return bool(json.loads(_THINKING_STATE_FILE.read_text(encoding="utf-8")).get("enable_thinking", True))
    except Exception:
        return True


_thinking_on = _load_thinking()


def get_thinking() -> bool:
    return _thinking_on


def set_thinking(on: bool) -> None:
    global _thinking_on
    _thinking_on = bool(on)
    try:
        _THINKING_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _THINKING_STATE_FILE.write_text(json.dumps({"enable_thinking": _thinking_on}), encoding="utf-8")
    except Exception:
        pass


def _registry_id_for_loaded(cfg: LabConfig, state: dict[str, Any] | None = None) -> str | None:
    """The registry id of the currently-loaded model — directly when lab-tracked, else resolved from
    the served gguf basename (so an adopted/external server can still be relaunched)."""
    state = state if state is not None else lab_state(cfg)
    mid = state.get("model_id")
    if mid and mid != "(external)" and _find_row(mid):
        return mid
    loaded = loaded_model_id(cfg, state)
    if not loaded:
        return None
    base = os.path.basename(str(loaded))
    for row in _registry_rows():
        if row.get("id") == loaded:
            return row.get("id")
        p = row.get("path")
        if p and os.path.basename(str(p)) == base:
            return row.get("id")
    return None


def set_thinking_and_relaunch(cfg: LabConfig, on: bool) -> dict[str, Any]:
    """Set the thinking default and RELAUNCH the current model so it takes effect everywhere — the
    live HoloChat pane reaches llama-server via LiteLLM, so only a relaunch (not a per-request flag)
    changes its behaviour. No-op relaunch if nothing is loaded.

    The stored flag only changes when it is TRUE of the server: with nothing loaded (applies at the
    next start) or after a successful relaunch. A relaunch that cannot run, or fails, puts the old
    flag back, so /lab and HoloChat never show a state the running server was not launched with
    (LAB-06)."""
    prev = get_thinking()
    state = lab_state(cfg)
    if not state.get("running"):
        set_thinking(on)
        return {"ok": True, "thinking": on, "reloaded": False,
                "note": "no model loaded — applies when you next start one"}
    mid = _registry_id_for_loaded(cfg, state)
    if not mid:
        return {"ok": False, "thinking": prev, "reloaded": False,
                "error": "the loaded model isn't in the registry — (re)start it from the LAB page to apply"}
    set_thinking(on)                    # _build_argv reads it: the relaunch must see the new flag
    try:
        res = switch_lab(cfg, mid)      # stop + relaunch the SAME model with the new launch flag
    except BaseException:
        set_thinking(prev)
        raise
    ok = bool(res.get("ok"))
    if not ok:
        set_thinking(prev)
    out = {"ok": ok, "thinking": on if ok else prev, "reloaded": ok, "model_id": mid}
    if not ok:
        out["error"] = (res.get("start") or {}).get("error") or res.get("error") or "relaunch failed"
    return out


# ---------------------------------------------------------------------------
# launch / stop
# ---------------------------------------------------------------------------

def engine_of(row: dict[str, Any]) -> str:
    """The row's engine: ``engine:`` when set, else llama.cpp (every row written before vLLM)."""
    return str(row.get("engine") or "llamacpp").strip().lower()


def _engine_name(row: dict[str, Any]) -> str:
    return "vLLM" if engine_of(row) == "vllm" else "llama-server"


def _engine_bin(cfg: LabConfig, row: dict[str, Any]) -> str | None:
    """Absolute path of the row's engine binary, or None. A bare name resolves on $PATH."""
    name = cfg.server.vllm_bin if engine_of(row) == "vllm" else cfg.server.bin
    if Path(name).exists():
        return str(name)
    return shutil.which(name)


def _child_env(cfg: LabConfig, row: dict[str, Any], bin_path: str) -> dict[str, str] | None:
    """The engine child's environment: inherited for llama-server; for vLLM the defaults in
    ``_VLLM_ENV`` + config ``vllm_env``, with the vllm venv's bin first on PATH (ninja)."""
    if engine_of(row) != "vllm":
        return None
    venv_bin = str(Path(bin_path).parent)
    return {
        **os.environ,
        **_VLLM_ENV,
        **{str(k): str(v) for k, v in (cfg.server.vllm_env or {}).items()},
        "PATH": venv_bin + os.pathsep + os.environ.get("PATH", ""),
        "VIRTUAL_ENV": str(Path(venv_bin).parent),
    }


def _ready_timeout(cfg: LabConfig, row: dict[str, Any]) -> int:
    if row.get("start_timeout_s"):
        return int(row["start_timeout_s"])
    if engine_of(row) == "vllm":
        return int(cfg.server.vllm_start_ready_timeout_seconds)
    return int(cfg.server.start_ready_timeout_seconds)


def _build_vllm_argv(cfg: LabConfig, row: dict[str, Any], bin_path: str) -> list[str]:
    """``vllm serve`` for a registry row. ``path`` is the model directory (a Hugging Face
    snapshot); the server is NAMED after the registry id so every caller's model name matches.
    Tool calls need the model family's parser (``tool_call_parser``: Qwen3.5 and later write
    ``<function=…>`` XML, which is ``qwen3_coder``); reasoning is split out by
    ``reasoning_parser``. Card-specific workarounds (KV dtype, attention backend) belong in the
    row's ``extra_args``."""
    port = int(row.get("port") or cfg.server.port)
    argv = [
        bin_path, "serve", str(row.get("path")),
        "--host", cfg.server.host,
        "--port", str(port),
        "--served-model-name", str(row["id"]),
        "--max-model-len", str(int(row.get("recommended_ctx") or 16384)),
        "--gpu-memory-utilization", str(row.get("gpu_memory_utilization") or 0.90),
        "--max-num-seqs", str(int(row.get("max_num_seqs") or 8)),
        "--enable-prefix-caching",
        "--allowed-origins", "[]",
    ]
    if row.get("supports_tools") and row.get("tool_call_parser"):
        argv += ["--enable-auto-tool-choice", "--tool-call-parser", str(row["tool_call_parser"])]
    if row.get("reasoning_parser"):
        argv += ["--reasoning-parser", str(row["reasoning_parser"])]
    if not _thinking_on:
        argv += ["--default-chat-template-kwargs", json.dumps({"enable_thinking": False})]
    extra = row.get("extra_args") or []
    if isinstance(extra, list):
        argv += [str(a) for a in extra]
    return argv


def _build_argv(cfg: LabConfig, row: dict[str, Any], bin_path: str | None = None) -> list[str]:
    if engine_of(row) == "vllm":
        return _build_vllm_argv(cfg, row, bin_path or cfg.server.vllm_bin)
    model_path = row.get("path") or cfg.server.model
    ctx = int(row.get("recommended_ctx") or cfg.server.context_size)
    kv = row.get("recommended_kv_quant") or cfg.server.cache_type_k
    port = int(row.get("port") or cfg.server.port)

    argv = [
        bin_path or cfg.server.bin,
        "-m", str(model_path),
        "--host", cfg.server.host,
        "--port", str(port),
        "-c", str(ctx),
        "--flash-attn", "on",
        "--cache-type-k", str(kv),
        "--cache-type-v", str(kv),
        "-ngl", str(cfg.server.n_gpu_layers or 999),
        "--jinja",
    ]
    # Offload N MoE expert layers to CPU RAM — lets a big MoE (e.g. 35B-A3B) fit on
    # a small GPU at some speed cost. 0 (default) keeps everything on the GPU.
    n_cpu_moe = int(row.get("recommended_n_cpu_moe") or 0)
    if n_cpu_moe > 0:
        argv += ["--n-cpu-moe", str(n_cpu_moe)]
    mmproj = row.get("mmproj_path")
    if mmproj:
        argv += ["--mmproj", str(mmproj)]
    # THINKING toggle: when off, default EVERY request (incl. the claude harness -> HoloChat) to a
    # non-reasoning answer. The model template honours chat_template_kwargs.enable_thinking; a
    # per-request value (e.g. the Lab chat box) still overrides this launch default.
    if not _thinking_on:
        argv += ["--chat-template-kwargs", json.dumps({"enable_thinking": False})]
    extra = row.get("extra_args") or []
    if isinstance(extra, list):
        argv += [str(a) for a in extra]
    return argv


def start_lab(cfg: LabConfig, model_id: str | None = None) -> dict[str, Any]:
    """Start the engine child (llama-server or vLLM) for `model_id` (or the default row)."""
    global _proc, _proc_meta

    with _LOCK:
        # Validate the requested model FIRST, so an unknown model is reported as
        # "not found in registry" (HTTP 400) even when a server is already running —
        # rather than being masked by the already-running guard below.
        mid = model_id or _default_model_id()
        if not mid:
            return _err("no model selected and no default in registry")
        row = _find_row(mid)
        if not row:
            return _err(f"model not found in registry: {mid!r}")

        if _proc is not None and _proc.poll() is None:
            return _err("a lab server is already running; stop or switch instead",
                        model_id=_proc_meta.get("model_id"))

        engine = engine_of(row)
        if engine not in ENGINES:
            return _err(f"unknown engine {engine!r} for {mid!r} (one of {', '.join(ENGINES)})",
                        model_id=mid)
        # vLLM answers a request that carries `tools` with HTTP 400 unless auto tool choice is on,
        # and auto tool choice needs the model family's parser. wavefront sends tools whenever it
        # guesses a tool-capable family — so a tools row without a parser would fail every turn.
        if engine == "vllm" and row.get("supports_tools") and not row.get("tool_call_parser"):
            return _err(f"{mid!r} says supports_tools but names no tool_call_parser — vLLM "
                        "refuses every request that sends tools without one (Qwen3.5+: qwen3_coder)",
                        model_id=mid)

        model_path = row.get("path")
        if not model_path or not Path(model_path).exists():
            what = "model directory" if engine == "vllm" else "model gguf"
            return _err(f"{what} not found on disk: {model_path!r}", model_id=mid)

        bin_path = _engine_bin(cfg, row)
        if not bin_path:
            name = cfg.server.vllm_bin if engine == "vllm" else cfg.server.bin
            return _err(f"{_engine_name(row)} binary not found: {name!r}")

        port = int(row.get("port") or cfg.server.port)
        url = f"http://{cfg.server.host}:{port}/v1/models"

        # Port-free precondition.
        if _http_ready(url):
            return _err(f"port {port} already has a server answering /v1/models", port=port)

        # Other large-model servers (manual gemma :8091 / agent stack :8101)
        # take turns with the Lab — refuse rather than stack a 2nd model.
        others = other_model_servers(cfg)
        if others:
            return _err(
                f"another llama-server is running on {others}; stop it before "
                "starting the Lab (one large model at a time — the Lab and the "
                "agent stack take turns)",
                other_ports=others, model_id=mid)

        # VRAM precondition.
        need = int(row.get("vram_mib") or cfg.server.start_min_vram_free_mib)
        need += int(cfg.server.vram_headroom_mib)
        if engine == "vllm":
            # vLLM claims gpu_memory_utilization x the WHOLE card at start, whatever the model
            # needs, and refuses to start when that much is not free.
            total = _vram_total_mib()
            if total > 0:
                need = max(need, int(float(row.get("gpu_memory_utilization") or 0.90) * total))
        free = _vram_free_mib()
        if free < 0:
            return _err("could not read free VRAM (nvidia-smi unavailable)")
        if free < need:
            return _err(
                f"insufficient free VRAM: need ~{need} MiB (model {row.get('vram_mib')} "
                f"+ {cfg.server.vram_headroom_mib} headroom), only {free} MiB free",
                vram_free_mib=free, vram_need_mib=need, model_id=mid,
            )

        argv = _build_argv(cfg, row, bin_path)
        _LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = _LOG_DIR / f"{mid}.log"
        logf = open(log_path, "ab", buffering=0)
        clear_props()
        global _cached_props_attempted
        _cached_props_attempted = False

        try:
            _proc = subprocess.Popen(
                argv,
                stdout=logf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=_child_env(cfg, row, bin_path),
                start_new_session=True,  # own process group so we can signal cleanly
            )
        except OSError as e:
            logf.close()
            return _err(f"failed to launch {_engine_name(row)}: {e!s}", argv=argv)
        finally:
            # The child holds its own copy of the fd; the parent doesn't need ours.
            # (Idempotent double-close on the except path is harmless.)
            logf.close()

        _proc_meta = {
            "model_id": mid,
            "engine": engine,
            "supports_tools": bool(row.get("supports_tools")),
            "port": port,
            "pid": _proc.pid,
            "log_path": str(log_path),
            "started_at": time.time(),
        }

    # Wait for readiness outside the lock (20-40s for a cold mmap; minutes for vLLM).
    ready = _wait_ready(url, _ready_timeout(cfg, row))
    with _LOCK:
        died = _proc is not None and _proc.poll() is not None
    if not ready:
        tail = _tail_log(log_path, 1500)
        # ``probe`` (B4) is the diagnostic the bare bool used to throw away: refused vs
        # HTTP 503 vs read-timeout. Additive, and only on the ok:False path.
        if died:
            stop_lab(cfg)  # reap the dead handle
            return _err(f"{_engine_name(row)} exited before becoming ready", model_id=mid,
                        probe=ready.reason, log_tail=tail)
        return _err(f"{_engine_name(row)} did not become ready before timeout", model_id=mid,
                    probe=ready.reason, log_tail=tail)

    cache_props(cfg.server.host, port, mid, row)
    return {"ok": True, "model_id": mid, "engine": engine, "port": port,
            "pid": _proc_meta.get("pid"), "ready": True}


def _tail_log(path: Path, nbytes: int) -> str:
    try:
        data = path.read_bytes()
        return data[-nbytes:].decode("utf-8", "replace")
    except OSError:
        return ""


def _pids_listening_on(port: int) -> list[int]:
    """EVERY pid listening on 127.0.0.1:<port> (``ss`` lists a forked child that inherited the
    socket — vLLM's EngineCore — beside the server that bound it). [] if unknown."""
    try:
        out = subprocess.run(
            ["ss", "-ltnpH", f"sport = :{port}"],
            capture_output=True, text=True, timeout=4,
         encoding="utf-8").stdout
        pids: list[int] = []
        for chunk in out.split("pid=")[1:]:
            num = ""
            for ch in chunk:
                if not ch.isdigit():
                    break
                num += ch
            if num and int(num) not in pids:
                pids.append(int(num))
        if pids:
            return pids
    except Exception:
        pass
    pid = _pid_listening_on(port)
    return [pid] if pid else []


def _pid_listening_on(port: int) -> int | None:
    """PID LISTENING on 127.0.0.1:<port> (best-effort: ss, then lsof). None if unknown."""
    try:
        out = subprocess.run(
            ["ss", "-ltnpH", f"sport = :{port}"],
            capture_output=True, text=True, timeout=4,
         encoding="utf-8").stdout
        i = out.find("pid=")
        if i != -1:
            j, num = i + 4, ""
            while j < len(out) and out[j].isdigit():
                num += out[j]
                j += 1
            if num:
                return int(num)
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"],
            capture_output=True, text=True, timeout=4,
         encoding="utf-8").stdout.strip()
        if out:
            return int(out.splitlines()[0])
    except Exception:
        pass
    return None


def _is_lab_engine_cmd(cmd: str) -> bool:
    return ("llama-server" in cmd or ("vllm" in cmd and " serve " in f"{cmd} ")
            or cmd.startswith("VLLM::"))


def _is_llama_server(pid: int) -> bool:
    """True if `pid` is a Lab engine — llama-server, ``vllm serve``, or one of vLLM's own worker
    processes (safety gate before kill). vLLM forks its EngineCore AFTER binding the port, so the
    listener ``ss`` reports first can be the worker, which renames itself ``VLLM::EngineCore``;
    a worker is accepted by its title or by a ``vllm serve`` parent (up to three levels)."""
    try:
        proc = psutil.Process(pid)
        for _ in range(4):
            if _is_lab_engine_cmd(" ".join(proc.cmdline())):
                return True
            proc = proc.parent()
            if proc is None:
                return False
        return False
    except Exception:
        return False


def _kill_pid(pid: int) -> None:
    """Ask the pid and the processes it started to exit, then force them after ~8 s (POSIX: its
    process group, SIGTERM then SIGKILL — ``observatory.platform.make_process_tree``)."""
    tree = make_process_tree(pid)
    tree.terminate()
    for _ in range(40):
        if not pid_alive(pid):
            return
        time.sleep(0.2)
    tree.kill()


def stop_lab(cfg: LabConfig) -> dict[str, Any]:
    """Stop the lab's llama-server.

    Normally terminates the tracked child. But if there is NO live tracked child
    (e.g. the server outlived an observatory restart and now shows as "external",
    or the child already exited) AND a llama-server is still answering on the lab
    port, adopt-and-stop that external process so the GPU + port are freed.
    """
    global _proc, _proc_meta

    _mark_all_streams_stopped()

    with _LOCK:
        p = _proc
        meta = dict(_proc_meta)

    if p is None or p.poll() is not None:
        with _LOCK:
            _proc = None
            _proc_meta = {}
        clear_props()
        port = int((meta.get("port") if meta else 0) or cfg.server.port)
        url = f"http://{cfg.server.host}:{port}/v1/models"
        if _http_ready(url):
            pids = _pids_listening_on(port)
            pid = next((p for p in pids if _is_llama_server(p)), pids[0] if pids else None)
            if pid and _is_llama_server(pid):
                _kill_pid(pid)
                return {"ok": True, "stopped": True, "external": True,
                        "pid": pid, "port": port,
                        "note": "stopped an untracked (external) llama-server on the lab port"}
            return {"ok": False, "port": port,
                    "error": f"a server is answering on :{port} but its pid could not be "
                             f"resolved/verified as a llama-server (pid={pid})"}
        return {"ok": True, "stopped": False, "note": "no tracked lab server"}

    # Graceful: terminate the server and every worker it started (its process group on POSIX).
    tree = make_process_tree(p.pid)
    tree.terminate()

    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        tree.kill()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    with _LOCK:
        _proc = None
        _proc_meta = {}
    clear_props()
    return {"ok": True, "stopped": True, "model_id": meta.get("model_id"),
            "pid": meta.get("pid")}


def switch_lab(cfg: LabConfig, model_id: str, **_ignore: Any) -> dict[str, Any]:
    """Stop the current lab server and start `model_id`. No HOLD check."""
    if not model_id:
        return _err("model_id required")
    row = _find_row(model_id)
    if not row:
        return _err(f"model not found in registry: {model_id!r}")

    stop_res = stop_lab(cfg)
    # Give VRAM a moment to be released by the dying process before we
    # re-measure for the start gate.
    if stop_res.get("stopped"):
        _wait_vram_release(cfg, timeout_s=20)

    start_res = start_lab(cfg, model_id=model_id)
    return {"ok": bool(start_res.get("ok")), "switched_to": model_id,
            "stop": stop_res, "start": start_res}


def _wait_vram_release(cfg: LabConfig, timeout_s: int = 20) -> None:
    """Block (briefly) until free VRAM stops climbing — i.e. the old model
    has been unmapped. Best-effort; returns on plateau or timeout."""
    deadline = time.time() + timeout_s
    last = _vram_free_mib()
    if last < 0:
        return
    stable = 0
    while time.time() < deadline:
        time.sleep(1.0)
        cur = _vram_free_mib()
        if cur < 0:
            return
        if cur <= last + 50:  # not climbing meaningfully anymore
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
        last = cur
