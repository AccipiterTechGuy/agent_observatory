"""HologramChat sound-service door — readiness plus a bounded, allowlisted set of operations.

Both Settings surfaces (Observatory web Settings and the desktop Station) show the same
truthful state for the two speaking engines and offer the one operation that fits it:

    engine      tier      service    what the service also does
    kokoro      voice     sidecar    the SAME process serves speech-to-text (/transcribe)
    chatterbox  gpu-tts   chatterbox nothing else (the sidecar proxies /speak engine=chatterbox)

Everything here REUSES suitectl / suite_control: install and repair are the transactional
tier installer (``suitectl.py install --tier <tier>``), start/restart/stop are ``suitectl.py
start|restart|stop <service>`` for exactly ONE service. There is no free-form command, path or
service name anywhere in this module's public surface: an operation is the pair
``(engine, action)`` looked up in :data:`OPERATIONS`, and every argv below is a literal.

Stop exists only for an engine whose service does nothing else: Chatterbox gives its GPU memory
back, while stopping the sidecar for Kokoro would also take the microphone's speech-to-text.

Long work runs as a TRACKED JOB: a fully detached runner process (``python -m
suite_control.voice_ops run <job>``) that records each step in a JSON file under
``.suite_install_logs/voice_ops/``. Only ONE voice job runs at a time — a second request while
one is alive returns the live job instead of spawning another, so repeated clicks and polls
can never stack installs. Reads never mutate: :func:`readiness` only reads the manifest, the
pidfiles and two health URLs, so a page load can never install or start anything.

This module lives in suite_control (a writer) on purpose: the Observatory's api/ package is
scanned read-only at import, so the route module only calls in here.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from .config import SuiteConfig, load_config
from .manifest import Manifest
from .services import LEGACY_CHATTERBOX_VENV, chatterbox_venv, venv_python

ENGINES = {
    "kokoro": {"tier": "voice", "service": "sidecar", "component": "voice",
               "label": "Kokoro",
               "assets": ("kokoro-onnx:kokoro-v1.0.onnx", "kokoro-onnx:voices-v1.0.bin"),
               "needs": "about 2 GB disk (Python environment + the 340 MB Kokoro v1.0 model "
                        "and voice bundle); CPU only, no GPU needed",
               "shared": "The voice sidecar also does speech-to-text: while it restarts or "
                         "installs, the microphone cannot transcribe (about 10-30 s for a "
                         "restart)."},
    "chatterbox": {"tier": "gpu-tts", "service": "chatterbox", "component": "gpu-tts",
                   "label": "Chatterbox",
                   "assets": ("chatterbox:original", "chatterbox:turbo"),
                   "needs": "about 8 GB disk (PyTorch environment + the Chatterbox original and "
                            "turbo models, ~6.8 GB downloaded once); a CUDA GPU with ~6.5 GB "
                            "free is strongly recommended — CPU works but is far slower than "
                            "real time",
                   "shared": ""},
}

# The ONLY operations. Each is a fixed list of steps; a step is ("suitectl", argv-tail) with a
# literal tail, or ("check-legacy",) for the read-only legacy-environment validation.
ACTIONS = ("install", "repair", "start", "restart", "stop", "cancel", "validate-legacy")

JOB_DIR_NAME = "voice_ops"
LOG_TAIL_BYTES = 6000
QUEUED_GRACE_S = 20.0


def _recovery_steps(engine: str, action: str, *, was_running: bool) -> list[list[str]]:
    """What runs after an install/repair FAILS or is CANCELLED part-way: finish or roll back an
    interrupted installer transaction (``repair --no-rebuild`` runs ``recover_interrupted`` and
    rebuilds nothing), then bring back the service that was running before the job — its
    previous runtime is what the transactional installer preserved. Nothing else."""
    if action not in ("install", "repair"):
        return []
    spec = ENGINES[engine]
    steps = [["suitectl", "repair", "--tier", spec["tier"], "--no-rebuild"]]
    if was_running:
        steps.append(["suitectl", "start", spec["service"]])
    return steps


def _operation_steps(engine: str, action: str, *, was_running: bool,
                     start_after: bool) -> list[list[str]]:
    spec = ENGINES[engine]
    tier, service = spec["tier"], spec["service"]
    if action in ("install", "repair"):
        steps: list[list[str]] = []
        if was_running:
            # the transactional installer refuses while its service runs; stop exactly it
            steps.append(["suitectl", "stop", service])
        steps.append(["suitectl", "install", "--tier", tier])
        if was_running or start_after:
            steps.append(["suitectl", "start", service])
        return steps
    if action == "start":
        return [["suitectl", "start", service]]
    if action == "restart":
        return [["suitectl", "restart", service]]
    if action == "stop" and not spec["shared"]:
        return [["suitectl", "stop", service]]
    if action == "validate-legacy" and engine == "chatterbox":
        return [["check-legacy"]]
    raise ValueError(f"{action} is not an operation for {engine}")


# --------------------------------------------------------------------------- reads
def _root(config: SuiteConfig | None) -> tuple[SuiteConfig, Path]:
    config = config or load_config(Path(__file__).resolve().parents[1])
    return config, config.root


def _get_json(url: str, timeout: float = 1.5) -> dict[str, Any] | None:
    try:
        req = urllib.request.Request(url, headers={"Connection": "close"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 — unreachable is a state, not an error
        return None


def _asset_state(manifest: Manifest, names: tuple[str, ...]) -> dict[str, Any]:
    """Cheap, honest asset check: recorded by a validated install AND still present at the
    recorded size (a full sha256 / load check is what Repair re-runs)."""
    recorded = manifest.data.get("assets") or {}
    out = {"missing": [], "changed": [], "ok": []}
    for name in names:
        rec = recorded.get(name)
        if not isinstance(rec, dict):
            out["missing"].append(name)
            continue
        path = Path(str(rec.get("path") or ""))
        if not path.exists():
            out["missing"].append(name)
            continue
        if path.is_dir():
            defect = _snapshot_state(path, rec)
            if defect:
                out["missing" if defect[0] == "missing" else "changed"].append(name)
                out.setdefault("why", {})[name] = defect[1]
                continue
        if rec.get("bytes") is not None and path.is_file():
            try:
                if path.stat().st_size != int(rec["bytes"]):
                    out["changed"].append(name)
                    continue
            except OSError:
                out["missing"].append(name)
                continue
        out["ok"].append(name)
    return out


def _snapshot_state(snapshot: Path, rec: dict) -> tuple[str, str] | None:
    """A recorded HF snapshot is usable only if its weights are really there. Bounded and
    stat-only (UI polls call this): interrupted downloads, dangling blob links, no weight
    file, or a path+size fingerprint different from the one recorded at install. The
    full blob-sha256 + offline load check is what Repair re-runs."""
    from .assets import _WEIGHT_SUFFIXES, _snapshot_fingerprint
    repo_dir = snapshot.parent.parent
    if any((repo_dir / "blobs").glob("*.incomplete")):
        return "missing", "interrupted download (.incomplete blobs)"
    try:
        entries = [p for p in snapshot.rglob("*") if p.is_symlink() or p.is_file()]
    except OSError as exc:
        return "missing", f"unreadable ({exc})"
    dangling = [p for p in entries if not p.exists()]
    if dangling:
        return "missing", f"{len(dangling)} dangling blob link(s)"
    if not any(p.suffix in _WEIGHT_SUFFIXES for p in entries):
        return "missing", "no model weight file"
    want = rec.get("fingerprint")
    if want and _snapshot_fingerprint(snapshot) != want:
        return "changed", "files differ from the install record (path/size fingerprint)"
    return None


def legacy_chatterbox(config: SuiteConfig) -> dict[str, Any]:
    """The pre-repo Chatterbox environment (~/.venvs/chatterbox-tts): reported, never used
    silently and never deleted. ``in_use`` is true only when CHATTERBOX_VENV names it."""
    path = LEGACY_CHATTERBOX_VENV
    present = venv_python(path).is_file()
    active = chatterbox_venv(config)
    try:
        in_use = present and active.resolve() == path.resolve()
    except OSError:
        in_use = False
    return {"path": str(path), "present": present, "in_use": in_use,
            "override_var": "CHATTERBOX_VENV",
            "how_to_reuse": (f"to reuse it after Validate passes, set CHATTERBOX_VENV={path} "
                             "in .suite.local.env (Install is then refused for that path, so "
                             "it is never replaced)")}


def readiness(engine: str, config: SuiteConfig | None = None, *,
              selected: str = "", job: dict | None = None) -> dict[str, Any]:
    """One engine's truthful state + the operations that fit it. Never mutates anything."""
    if engine not in ENGINES:
        raise ValueError(f"unknown engine {engine!r}")
    config, root = _root(config)
    spec = ENGINES[engine]
    from .manager import SuiteManager      # psutil import kept off module import
    manager = SuiteManager(config, output=lambda *_: None)
    manifest = Manifest.load(root)
    comp = (manifest.data.get("components") or {}).get(spec["component"]) or {}
    venv = chatterbox_venv(config) if engine == "chatterbox" else (
        root / "agent_observatory" / "voice" / ".venv")
    runtime_present = venv_python(venv).is_file()
    assets = _asset_state(manifest, spec["assets"])
    svc_spec = manager.specs[spec["service"]]
    svc = manager.state(svc_spec)
    service_state = str(svc.get("state"))
    health: dict[str, Any] | None = None
    engine_up = False
    if service_state == "running":
        if engine == "kokoro":
            health = _get_json(f"http://{config.sidecar_host}:{config.sidecar_port}/tts_health")
            engine_up = bool(health and health.get("kokoro"))
        else:
            health = _get_json(svc_spec.url)
            engine_up = bool(health and health.get("ok"))
    detail: list[str] = []
    if not runtime_present:
        state = "not-installed"
        detail.append(f"no Python environment at {venv}")
    elif not comp:
        state = "not-installed"
        detail.append("an environment exists but no validated install is recorded in "
                      ".suite_manifest.json — Install validates it (packages, models, smoke)")
    elif assets["missing"] or assets["changed"]:
        state = "assets-missing" if assets["missing"] else "assets-corrupt"
        why = assets.get("why") or {}
        if assets["missing"]:
            detail.append("missing model files: " + ", ".join(
                n + (f" ({why[n]})" if n in why else "") for n in assets["missing"]))
        if assets["changed"]:
            detail.append("model files changed since install: " + ", ".join(
                n + (f" ({why[n]})" if n in why else "") for n in assets["changed"]))
    elif service_state == "running":
        state = "ready" if engine_up else "failed"
        if not engine_up:
            detail.append("the service answers but reports this engine unavailable")
    elif service_state == "starting":
        state = "starting"
    elif service_state == "stopped":
        state = "stopped"
    elif service_state == "unsupported":
        state = "unsupported"
        detail.append(str(svc.get("reason") or ""))
    else:                                   # collision / unknown
        state = "failed"
        detail.append(str(svc.get("reason") or service_state))
    if comp.get("degraded"):
        detail.append("installed degraded: " + json.dumps(comp["degraded"]))
    last_job = job if job and job.get("engine") == engine else None
    running_job = bool(last_job and last_job.get("state") in LIVE_STATES)
    if running_job and last_job.get("phase") == "recovery":
        # a failed or cancelled install/repair is putting things back: the job still owns
        # the door until it finishes, so nothing else is offered meanwhile
        state = "recovering"
        detail.append(f"{last_job['action']} "
                      + ("was cancelled" if last_job.get("state") == "cancelling" else "failed")
                      + " — recovering: " + ", ".join(last_job.get("recovery_steps") or []))
    elif running_job and last_job.get("state") == "cancelling":
        state = "cancelling"
        detail.append(f"cancel requested — stopping {last_job['action']} step "
                      f"{last_job.get('step') or 0}/{len(last_job.get('steps') or [])}; "
                      "recovery follows if anything was changed")
    elif running_job:
        state = {"install": "installing", "repair": "repairing", "start": "starting",
                 "restart": "starting", "stop": "stopping",
                 "validate-legacy": state}.get(last_job["action"], state)
    elif last_job and last_job.get("state") == "failed" and state not in ("ready",):
        detail.append(f"last {last_job['action']} failed: {last_job.get('error') or 'see log'}")
    actions: list[str] = []
    stop = [] if spec["shared"] else ["stop"]
    if running_job:
        if last_job["action"] in ("install", "repair", "validate-legacy") \
                and last_job.get("state") != "cancelling" and last_job.get("phase") != "recovery":
            actions = ["cancel"]
    elif state == "not-installed":
        actions = ["install"]
    elif state in ("assets-missing", "assets-corrupt"):
        actions = ["repair"]
    elif state == "stopped":
        actions = ["start", "repair"]
    elif state == "ready":
        actions = ["restart"] + stop
    elif state == "starting":
        actions = stop                      # a load that never finishes must stay stoppable
    elif state == "failed":
        actions = ["restart", "repair"] + stop if service_state == "running" else ["repair"]
        if service_state == "collision":
            actions = []
            detail.append(f"port {svc_spec.port} is held by another process — sound controls "
                          "never kill foreign processes; stop it yourself, then Start")
    if engine == "chatterbox" and not running_job \
            and state in ("not-installed", "stopped", "failed", "unsupported") \
            and legacy_chatterbox(config)["present"] and not legacy_chatterbox(config)["in_use"]:
        actions.append("validate-legacy")
    result = {
        "engine": engine, "label": spec["label"], "tier": spec["tier"],
        "service": spec["service"], "selected": engine == selected,
        "state": state, "detail": [d for d in detail if d], "actions": actions,
        "service_state": service_state, "service_reason": svc.get("reason"),
        "runtime": {"venv": str(venv), "present": runtime_present,
                    "python_version": comp.get("python_version"),
                    "installed_at": comp.get("installed_at"),
                    "lock_path": comp.get("lock_path"),
                    "last_smoke": comp.get("last_smoke")},
        "assets": assets, "health": health, "needs": spec["needs"],
        "shared_role": spec["shared"], "job": last_job,
    }
    if engine == "chatterbox":
        result["legacy"] = legacy_chatterbox(config)
        if health:
            result["device"] = health.get("device")
            result["models_available"] = health.get("models_available")
    return result


# --------------------------------------------------------------------------- speech-to-text
STT_LABELS = {"parakeet": "Parakeet", "nemotron": "Nemotron"}


def _nemotron_default_dir(root: Path) -> str:
    """vtt/nemotron.py's own default model dir (read, never imported: different venv)."""
    import ast
    try:
        tree = ast.parse((root / "video_transformation_to_text" / "vtt" / "nemotron.py")
                         .read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "_DEFAULT_MODEL_DIR"
                                                    for t in node.targets):
                return ast.literal_eval(node.value.args[0])
    except (OSError, SyntaxError, ValueError, AttributeError, IndexError):
        pass
    return ""


NEMO_PROBE = r'''
import importlib.util, json, os, sys
out = {"executable": sys.executable, "python": sys.version.split()[0],
       "torch": importlib.util.find_spec("torch") is not None,
       "nemo": importlib.util.find_spec("nemo") is not None, "cuda": None}
if out["torch"]:
    os.environ["PYTORCH_NVML_BASED_CUDA_CHECK"] = "1"     # NVML only: no CUDA context
    try:
        import torch
        out["torch_version"] = torch.__version__
        out["cuda"] = bool(torch.cuda.is_available())
    except Exception as e:
        out["torch_error"] = f"{type(e).__name__}: {e}"
print("NEMO_PROBE " + json.dumps(out))
'''
NEMO_PROBE_TIMEOUT_S = 60.0
NEMO_PROBE_TTL_S = 600.0
_nemo_probe_cache: dict[tuple, dict[str, Any]] = {}
_nemo_probe_guard = threading.Lock()


def _nemo_checkpoint(model_dir: Path) -> Path | None:
    """The checkpoint vtt/nemotron.py would load (same pick rule), or None."""
    try:
        matches = sorted(model_dir.glob("*.nemo")) if model_dir.is_dir() else []
    except OSError:
        return None
    preferred = [p for p in matches if "nemotron" in p.name.lower()]
    return (preferred or matches or [None])[0]


def _check_nemo_archive(path: Path) -> str:
    """"" when ``path`` is a plausible NeMo archive; otherwise what is wrong. Headers only:
    an uncompressed .nemo is a tar whose member index is read by seeking (the weights are
    never read); a gzip one is accepted on its magic alone."""
    import tarfile
    try:
        with open(path, "rb") as fh:
            head = fh.read(512)
    except OSError as exc:
        return f"checkpoint unreadable ({exc})"
    if head[:2] == b"\x1f\x8b":
        return ""
    if head[257:262] != b"ustar":
        return f"{path.name} is not a NeMo archive (no tar header)"
    try:
        with tarfile.open(path, "r:") as tar:
            for n, member in enumerate(tar):
                if member.name.rsplit("/", 1)[-1] == "model_config.yaml":
                    return ""
                if n > 256:
                    break
    except (tarfile.TarError, OSError) as exc:
        return f"{path.name} is a damaged archive ({exc})"
    return f"{path.name} has no model_config.yaml — not a NeMo model"


def _probe_nemo_runtime(python: Path, cwd: Path, launch_env: dict[str, str]) -> dict[str, Any]:
    """Ask the interpreter that SERVES transcription whether it has torch, NeMo and CUDA,
    under the service's EXACT launch environment (``services.vtt_launch_env``: the resolved
    service environment with its overrides, e.g. ``CUDA_VISIBLE_DEVICES=`` for CPU-only) and
    cwd, user site included — no ``-I``. find_spec + an NVML device check: imports no NeMo,
    loads no model, allocates no GPU, writes no bytecode (-B)."""
    env = dict(launch_env)
    try:
        cp = subprocess.run([str(python), "-B", "-c", NEMO_PROBE], capture_output=True,
                            text=True, timeout=NEMO_PROBE_TIMEOUT_S, stdin=subprocess.DEVNULL,
                            cwd=str(cwd), env=env)
    except subprocess.TimeoutExpired:
        return {"error": f"the runtime check timed out after {NEMO_PROBE_TIMEOUT_S:.0f} s"}
    except OSError as exc:
        return {"error": f"the runtime check could not run {python} ({exc})"}
    for line in cp.stdout.splitlines():
        if line.startswith("NEMO_PROBE "):
            try:
                return json.loads(line[len("NEMO_PROBE "):])
            except ValueError:
                break
    return {"error": f"the runtime check failed (exit {cp.returncode}): "
                     + (cp.stderr.strip().splitlines() or ["no output"])[-1][:300]}


def _env_digest(env: dict[str, str]) -> str:
    import hashlib
    return hashlib.sha256(json.dumps(sorted(env.items())).encode()).hexdigest()


def _probe_key(python: Path, ckpt: Path, env: dict[str, str]) -> tuple:
    def stamp(p: Path):
        try:
            st = p.stat()
            return (st.st_size, st.st_mtime_ns)
        except OSError:
            return None
    # installing a package changes its site-packages directory, so the key follows it
    site = sorted(python.parent.parent.glob("lib/python*/site-packages"))
    # the launch environment decides imports and devices (CUDA_VISIBLE_DEVICES, PYTHONPATH…):
    # a verdict measured under one environment never answers for another
    return (str(python), stamp(python), tuple(stamp(d) for d in site), str(ckpt), stamp(ckpt),
            _env_digest(env))


def _nemotron_runtime(python: Path, ckpt: Path, cwd: Path, launch_env: dict[str, str]
                      ) -> dict[str, Any]:
    """The cached verdict for (serving interpreter, checkpoint): ``{"status": "checking"}``
    while the bounded check runs in the background (a page poll never waits for it), then
    ``{"status": "ok"|"failed", "why": ..., "probe": ...}``. Re-checked when the interpreter,
    its packages or the checkpoint change, or after NEMO_PROBE_TTL_S."""
    key = _probe_key(python, ckpt, launch_env)
    with _nemo_probe_guard:
        hit = _nemo_probe_cache.get(key)
        if hit and (hit["status"] == "checking"
                    or time.time() - hit.get("at", 0) < NEMO_PROBE_TTL_S):
            return dict(hit)
        _nemo_probe_cache.clear()
        _nemo_probe_cache[key] = {"status": "checking", "at": time.time()}

    def work():
        problems = [_check_nemo_archive(ckpt)]
        probe = _probe_nemo_runtime(python, cwd, launch_env)
        missing = [n for n in ("torch", "nemo") if probe.get(n) is False]
        if probe.get("error"):
            problems.append(probe["error"])
        elif missing:
            problems.append(" and ".join({"torch": "torch", "nemo": "NeMo (nemo_toolkit[asr])"}[m]
                                         for m in missing)
                            + f" not installed in the speech-to-text interpreter {python}")
        elif probe.get("torch_error"):
            problems.append(f"torch does not import: {probe['torch_error']}")
        elif probe.get("cuda") is False:
            hidden = launch_env.get("CUDA_VISIBLE_DEVICES")
            problems.append(
                "the speech-to-text service runs CPU-only (CUDA_VISIBLE_DEVICES="
                f"{hidden!r} in its environment) and Nemotron needs a CUDA GPU"
                if hidden is not None and hidden.strip() in ("", "-1") else
                "torch in the speech-to-text interpreter sees no CUDA GPU")
        why = "; ".join(p for p in problems if p)
        with _nemo_probe_guard:
            _nemo_probe_cache[key] = {"status": "failed" if why else "ok", "why": why,
                                      "probe": probe, "at": time.time()}
    threading.Thread(target=work, daemon=True, name="nemotron-runtime-check").start()
    return {"status": "checking", "at": time.time()}


def stt_readiness(config: SuiteConfig | None = None, *, requested: str = "") -> dict[str, Any]:
    """Which transcription engines can REALLY run, and which one a recording will get.

    Read-only, no model load. Parakeet: its installed model + the speech service. Nemotron:
    the interpreter suitectl actually serves VTT with (``.venv_nemo`` when present, else
    ``.venv``) is ASKED whether torch, NeMo and a CUDA GPU are there, and the checkpoint VTT
    would load must be a NeMo archive. Files merely existing are not enough. That check runs
    in the background and is cached, so meanwhile Nemotron reads ``checking``.

    An explicitly requested engine that cannot run does NOT fall back: VTT answers
    ``ok: false`` ("nemotron: torch is not installed …", measured 2026-10-30), so every
    recording fails until the operator picks Parakeet or the service default. This says so
    BEFORE the operator speaks. ``requested`` is the setting; ``effective`` is the engine that
    will actually answer ("" = none will)."""
    config, root = _root(config)
    from .manager import SuiteManager
    from .services import _vtt_spec, vtt_launch_env
    manager = SuiteManager(config, output=lambda *_: None)
    side = manager.state(manager.specs["sidecar"])
    vtt = manager.state(manager.specs["vtt"])
    manifest = Manifest.load(root)
    service_up = bool(side.get("healthy")) and bool(vtt.get("healthy"))
    argv, _spec_env = _vtt_spec(config)
    serving_python = Path(argv[0]) if argv else None
    parakeet = _asset_state(manifest, ("parakeet:tdt-0.6b-v3-int8",))
    p_installed = not parakeet["missing"] and not parakeet["changed"]
    p_status = ("not-installed" if not p_installed else "available" if service_up
                else "service-down")
    engines: dict[str, dict[str, Any]] = {
        "parakeet": {"label": "Parakeet", "installed": p_installed, "status": p_status,
                     "detail": "" if p_installed else "Parakeet model not installed "
                               "(suitectl install --tier voice-in)"},
    }
    model_dir = Path(config.vtt_nemotron_dir or _nemotron_default_dir(root) or "/nonexistent")
    ckpt = _nemo_checkpoint(model_dir)
    if serving_python is None or ckpt is None:
        missing = ([] if serving_python else ["video_transformation_to_text/.venv_nemo"]) \
            + ([] if ckpt else [f"a .nemo checkpoint in {model_dir}"])
        n = {"status": "not-installed", "installed": False,
             "detail": "needs the CUDA speech-to-text install: " + ", ".join(missing) + " missing"}
    else:
        verdict = _nemotron_runtime(serving_python, ckpt, root / "video_transformation_to_text",
                                    vtt_launch_env(config))
        if verdict["status"] == "checking":
            n = {"status": "checking", "installed": None,
                 "detail": f"checking whether {serving_python} can run {ckpt.name}…"}
        elif verdict["status"] == "failed":
            n = {"status": "failed", "installed": False, "detail": verdict.get("why") or ""}
        else:
            n = {"status": "available" if service_up else "service-down", "installed": True,
                 "detail": f"torch + NeMo + CUDA present; {ckpt.name} loads on the first "
                           "recording"}
        n["checkpoint"] = str(ckpt)
        n["runtime"] = verdict.get("probe")
    engines["nemotron"] = dict(n, label="Nemotron")
    for e in engines.values():
        e["available"] = e["status"] == "available"
    want = requested if requested in engines else "parakeet"
    w = engines[want]
    effective, note = "", ""
    if w["available"]:
        effective = want
    elif not service_up:
        note = "speech-to-text is not running: " + "; ".join(
            f"{n} {st.get('state')}" for n, st in (("voice sidecar", side), ("VTT", vtt))
            if not st.get("healthy"))
    elif w["status"] == "checking":
        note = f"checking whether {w['label']} can run here…"
    elif requested:
        note = (f"{w['label']} cannot run here, so recordings will FAIL to transcribe — "
                f"choose Parakeet or Service default ({w['detail']})")
    else:
        note = "no transcription engine installed"
    return {"requested": requested, "effective": effective, "note": note,
            "service_up": service_up, "sidecar_state": side.get("state"),
            "vtt_state": vtt.get("state"),
            "serving_python": str(serving_python) if serving_python else None,
            "engines": engines}


# --------------------------------------------------------------------------- jobs
def job_dir(root: Path) -> Path:
    return root / ".suite_install_logs" / JOB_DIR_NAME


def _job_path(root: Path, job_id: str) -> Path:
    if not job_id or not all(c.isalnum() or c == "-" for c in job_id) or len(job_id) > 64:
        raise ValueError("bad job id")
    return job_dir(root) / f"{job_id}.json"


def _write_job(root: Path, job: dict[str, Any]) -> None:
    path = _job_path(root, job["id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(job, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _pid_alive(pid: Any) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (TypeError, ValueError, ProcessLookupError):
        return False
    except PermissionError:
        return True
    try:                                      # a zombie is not a live runner
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            return fh.read().split(")")[-1].split()[0] != "Z"
    except OSError:
        return True


LIVE_STATES = ("queued", "running", "cancelling")


def _jobs_lock(root: Path):
    """ONE cross-process lock for every job-state transition (reserve, start, cancel,
    finish): the Station and web Settings, and the runner itself, are different processes."""
    from .platform import exclusive_file_lock
    jdir = job_dir(root)
    jdir.mkdir(parents=True, exist_ok=True)
    return exclusive_file_lock(jdir / ".lock")


def _load_job(root: Path, job_id: str) -> dict[str, Any] | None:
    try:
        job = json.loads(_job_path(root, job_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return job if isinstance(job, dict) else None


def _stale_reason(job: dict[str, Any]) -> str:
    """Why a job that LOOKS live is really over ("" when it is genuinely live)."""
    if job.get("state") in ("running", "cancelling") and job.get("pid") \
            and not _pid_alive(job["pid"]):
        return ("the job runner died without finishing (the next Install/Repair finishes or "
                "rolls back any interrupted step)")
    if job.get("state") == "queued" \
            and time.time() - float(job.get("created_at") or 0) > QUEUED_GRACE_S:
        return "the job runner never started"
    return ""


def _settle_stale_locked(root: Path) -> None:
    """Persist what read_job only SHOWS: a queued job whose runner never started, or a
    running one whose runner died, is written ``failed``. Caller holds the jobs lock. Every
    writer calls this first, so a reservation that was shown as failed (and replaced) can
    never be picked up later by its delayed runner."""
    try:
        paths = list(job_dir(root).glob("*.json"))
    except OSError:
        return
    for path in paths:
        job = _load_job(root, path.stem)
        if job and job.get("state") in LIVE_STATES:
            why = _stale_reason(job)
            if why:
                job.update(state="failed", error=why, finished_at=time.time())
                _write_job(root, job)


def read_job(root: Path, job_id: str) -> dict[str, Any] | None:
    job = _load_job(root, job_id)
    if job is None:
        return None
    why = _stale_reason(job)
    if why:
        job = dict(job, state="failed", error=why)
    log = Path(str(job.get("log_path") or ""))
    try:
        with open(log, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - LOG_TAIL_BYTES))
            job["log_tail"] = fh.read().decode("utf-8", "replace")
    except OSError:
        job["log_tail"] = ""
    return job


def latest_job(root: Path) -> dict[str, Any] | None:
    try:
        files = sorted(job_dir(root).glob("*.json"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    for path in reversed(files):
        job = read_job(root, path.stem)
        if job:
            return job
    return None


def active_job(root: Path) -> dict[str, Any] | None:
    job = latest_job(root)
    return job if job and job.get("state") in LIVE_STATES else None


def request(engine: str, action: str, config: SuiteConfig | None = None, *,
            start_after: bool = False, selected: str = "") -> tuple[dict[str, Any], bool]:
    """Start (or join) a tracked job. Returns (job, created). Raises ValueError for anything
    outside the allowlist and RuntimeError when the state does not allow the action.

    ``selected`` is the operator's speaking engine: a job that makes it runnable goes on to
    start it, because choosing an engine before it was installed never got to start it.

    The whole check -> reserve -> spawn sequence holds the jobs lock, so two simultaneous
    requests (Station and web Settings, or a double click) can never both create a job."""
    if engine not in ENGINES:
        raise ValueError(f"unknown engine {engine!r}")
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}")
    if action == "stop" and ENGINES[engine]["shared"]:
        raise ValueError(f"{ENGINES[engine]['label']} has no Stop: {ENGINES[engine]['shared']}")
    config, root = _root(config)
    if action == "cancel":
        live = active_job(root)
        if not live or live.get("engine") != engine:
            raise RuntimeError("no running job to cancel for this engine")
        return cancel(root, live["id"]), False
    with _jobs_lock(root):
        _settle_stale_locked(root)
        live = active_job(root)
        if live:
            if live.get("engine") == engine and live.get("action") == action:
                return live, False             # a repeated click joins the running job
            raise RuntimeError(f"another sound operation is running ({live.get('engine')} "
                               f"{live.get('action')}); wait for it or cancel it")
        if engine == "chatterbox" and action in ("install", "repair") \
                and legacy_chatterbox(config)["in_use"]:
            raise RuntimeError(
                "CHATTERBOX_VENV points at the legacy environment "
                f"{LEGACY_CHATTERBOX_VENV}; installing would REPLACE it. Remove the override "
                "to install the repo environment, or keep using the legacy one as-is")
        state = readiness(engine, config)
        if action == "validate-legacy" and not state.get("legacy", {}).get("present"):
            raise RuntimeError("no legacy Chatterbox environment to validate")
        was_running = state["service_state"] in ("running", "starting")
        if action in ("start",) and state["state"] in ("not-installed", "assets-missing",
                                                       "assets-corrupt", "unsupported"):
            raise RuntimeError(f"{ENGINES[engine]['label']} cannot start: {state['state']} — "
                               f"use {'Install' if state['state'] == 'not-installed' else 'Repair'}")
        if action == "stop" and not was_running:
            raise RuntimeError(f"{ENGINES[engine]['label']} is not running")
        # an engine that was installed and stopped stays stopped: Stop, then Repair, must not
        # bring it back and take the GPU again
        if engine == selected and action in ("install", "repair") \
                and state["state"] in ("not-installed", "assets-missing", "assets-corrupt"):
            start_after = True
        steps = _operation_steps(engine, action, was_running=was_running,
                                 start_after=start_after)
        recovery = _recovery_steps(engine, action, was_running=was_running)
        job_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        jdir = job_dir(root)
        job = {"id": job_id, "engine": engine, "action": action,
               "tier": ENGINES[engine]["tier"], "service": ENGINES[engine]["service"],
               "steps": [" ".join(st) for st in steps],
               "recovery_steps": [" ".join(st) for st in recovery],
               "was_running": was_running, "step": 0, "state": "queued",
               "created_at": time.time(), "finished_at": None, "error": None,
               "exit_codes": [], "recovery": None, "log_path": str(jdir / f"{job_id}.log"),
               "pid": None, "root": str(root)}
        _write_job(root, job)
        # spawned UNDER the lock: the runner's first act is to take the same lock, so it
        # cannot start until this reservation is complete
        subprocess.Popen(
            [sys.executable, "-m", "suite_control.voice_ops", "run", job_id],
            cwd=str(root), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True,
            env=dict(os.environ, PYTHONPATH=str(root)))
    return read_job(root, job_id) or job, True


def cancel(root: Path, job_id: str) -> dict[str, Any]:
    """Cancel a queued or running install/repair/validate. A queued job is cancelled before
    its runner can start it (the runner checks under the same lock). A running job is asked
    to stop: its current step is interrupted, then the runner performs the recovery steps
    (installer transaction recovery, restore the previously running service) and records
    ``cancelled`` with what recovery did. Cancelling twice is idempotent."""
    with _jobs_lock(root):
        _settle_stale_locked(root)
        job = _load_job(root, job_id)
        if not job or job.get("state") not in LIVE_STATES:
            raise RuntimeError("that job is not running")
        if job["action"] not in ("install", "repair", "validate-legacy"):
            raise RuntimeError("start/restart/stop cannot be cancelled; it finishes or times out")
        if job["state"] == "cancelling":
            return read_job(root, job_id) or job
        if job["state"] == "queued":
            job.update(state="cancelled", finished_at=time.time(),
                       error="cancelled before it started — nothing was changed")
            _write_job(root, job)
            return read_job(root, job_id) or job
        job.update(state="cancelling", cancel_requested_at=time.time())
        _write_job(root, job)
        pid = job.get("pid")
    try:
        # the runner leads its own session: this reaches the runner (which records and
        # recovers) and the step it is running (which stops)
        os.killpg(int(pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError, TypeError, ValueError):
        pass
    return read_job(root, job_id) or job


# --------------------------------------------------------------------------- runner
LEGACY_CHECK = r'''
import json, sys, time, importlib.metadata as md
out = {"python": sys.version.split()[0], "executable": sys.executable, "packages": {}}
for name in ("chatterbox-tts", "torch", "torchaudio", "resemble-perth", "setuptools",
             "transformers", "diffusers"):
    try: out["packages"][name] = md.version(name)
    except Exception: out["packages"][name] = None
try:
    import os
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    from chatterbox.tts import ChatterboxTTS
    t = time.time(); m = ChatterboxTTS.from_pretrained(device="cpu")
    out["load_s"] = round(time.time() - t, 1)
    t = time.time(); wav = m.generate("Legacy environment check.")
    out["synth_s"] = round(time.time() - t, 1); out["samples"] = int(wav.shape[-1])
    out["ok"] = out["samples"] > 0
except Exception as e:
    out["ok"] = False; out["error"] = f"{type(e).__name__}: {e}"
print("LEGACY_CHECK " + json.dumps(out))
sys.exit(0 if out["ok"] else 1)
'''


def _service_not_up(config: SuiteConfig, service: str) -> str:
    """"" when the service answers health; otherwise why not, with its log's last error."""
    from .manager import SuiteManager
    manager = SuiteManager(config, output=lambda *_: None)
    spec = manager.specs[service]
    deadline = time.time() + 5.0
    while True:
        st = manager.state(spec)
        if st.get("healthy"):
            return ""
        if time.time() > deadline:
            break
        time.sleep(1.0)
    why = ""
    try:
        lines = Path(spec.logfile).read_text(encoding="utf-8", errors="replace").splitlines()
        # uvicorn's closing "Application startup failed" comes after the line that says why
        hits = [ln for ln in lines[-200:] if ("Error" in ln or "error:" in ln.lower())
                and "Application startup failed" not in ln]
        # long enough for a torch out-of-memory report AND the "free the GPU" advice after it
        why = (hits[-1] if hits else (lines[-1] if lines else "")).strip()[:1200]
    except OSError:
        pass
    return (f"{service} is not running after the step (state: {st.get('state')})"
            + (f" — {why}" if why else "") + f"; log: {spec.logfile}")


def _step_argv(root: Path, config: SuiteConfig, step: str) -> tuple[list[str], dict]:
    parts = step.split()
    if parts[0] == "suitectl":
        return [sys.executable, str(root / "suitectl.py"), *parts[1:]], dict(os.environ)
    # check-legacy: the legacy interpreter, isolated. -I: no user site / cwd imports;
    # -B: write no .pyc into an env we do not own. The same offline cache the launcher forces.
    env = dict(os.environ, HF_HOME=str(config.hf_cache),
               HF_HUB_CACHE=str(Path(config.hf_cache) / "hub"),
               HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
    return [str(venv_python(LEGACY_CHATTERBOX_VENV)), "-I", "-B", "-c", LEGACY_CHECK], env


def _spawn_step(root: Path, config: SuiteConfig, step: str, log):
    # same process group as the runner (no new session): a Cancel's killpg reaches it
    argv, env = _step_argv(root, config, step)
    return subprocess.Popen(argv, cwd=str(root), stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, env=env)


def _dispatch_step(root: Path, job_id: str, index: int, config: SuiteConfig, step: str,
                   log, cancel_flag: dict):
    """The cancel check and the child's spawn are ONE transition under the jobs lock, so a
    Cancel either lands first (nothing is spawned) or after the child exists (its SIGTERM
    reaches the child). Only the spawn is inside the lock, never the wait for the child.
    Returns the child, or None when the job was cancelled."""
    with _jobs_lock(root):
        current = _load_job(root, job_id) or {}
        if cancel_flag["set"] or current.get("state") != "running":
            cancel_flag["set"] = True
            return None
        current.update(step=index + 1, dispatched=int(current.get("dispatched") or 0) + 1)
        _write_job(root, current)
        return _spawn_step(root, config, step, log)


def _finish_step(config: SuiteConfig, step: str, proc, log) -> tuple[int, str]:
    """Wait for one step; (exit code, problem). A start/restart that exits 0 over a service
    that does not answer is a failure: suitectl only WARNs when an OPTIONAL service dies."""
    code = proc.wait()
    if code != 0:
        return code, f"exited {code}"
    parts = step.split()
    if parts[0] == "suitectl" and parts[1] in ("start", "restart"):
        down = _service_not_up(config, parts[2])
        if down:
            log.write(f"\n{down}\n".encode())
            return 1, down
    return 0, ""


def _run_step(root: Path, config: SuiteConfig, step: str, log) -> tuple[int, str]:
    """Run one recovery step unconditionally (recovery is what makes a cancel safe)."""
    return _finish_step(config, step, _spawn_step(root, config, step, log), log)


def _only_the_start_failed(job: dict, step: str) -> bool:
    """The start that follows an install of a service that was not running. The install is
    committed and nothing ran before it, so there is nothing to recover or bring back."""
    return (job.get("action") in ("install", "repair") and not job.get("was_running")
            and step.split()[:2] == ["suitectl", "start"])


def _update(root: Path, job_id: str, **fields) -> dict[str, Any]:
    with _jobs_lock(root):
        job = _load_job(root, job_id) or {}
        job.update(fields)
        _write_job(root, job)
        return job


def _run_job(root: Path, job_id: str) -> int:
    # START under the lock: a job cancelled while queued, a reservation that expired (and was
    # reported failed, maybe already replaced), or one superseded by another live job is
    # never started — the runner must still OWN the reservation
    with _jobs_lock(root):
        _settle_stale_locked(root)
        job = _load_job(root, job_id)
        if not job or job.get("state") != "queued":
            return 2
        others = [p.stem for p in job_dir(root).glob("*.json") if p.stem != job_id
                  and (_load_job(root, p.stem) or {}).get("state") in LIVE_STATES]
        if others:
            job.update(state="failed", finished_at=time.time(),
                       error=f"superseded by job {others[0]} — nothing was run")
            _write_job(root, job)
            return 2
        job.update(state="running", pid=os.getpid(), started_at=time.time())
        _write_job(root, job)
    cancel_flag = {"set": False}

    def on_term(_sig, _frame):
        cancel_flag["set"] = True             # the current step's child got it too and stops
    signal.signal(signal.SIGTERM, on_term)
    config = load_config(root)
    code, error = 0, None
    with open(job["log_path"], "ab", buffering=0) as log:
        dispatched = 0
        installed_ok = False
        for i, step in enumerate(job["steps"]):
            current = _load_job(root, job_id) or {}
            if cancel_flag["set"] or current.get("state") == "cancelling":
                cancel_flag["set"] = True
                break
            _update(root, job_id, step=i + 1)
            log.write(f"\n=== step {i + 1}/{len(job['steps'])}: {step}\n".encode())
            proc = _dispatch_step(root, job_id, i, config, step, log, cancel_flag)
            if proc is None:
                log.write(b"cancelled before this step started\n")
                break
            dispatched += 1
            code, problem = _finish_step(config, step, proc, log)
            job["exit_codes"].append(code)
            _update(root, job_id, exit_codes=list(job["exit_codes"]))
            if cancel_flag["set"]:
                break
            if code != 0:
                error = f"step {i + 1} ({step}): {problem}"
                if _only_the_start_failed(job, step):
                    installed_ok = True
                    error = f"installed, but it did not start: {problem}"
                break
        recovery = None
        if (cancel_flag["set"] or error) and job.get("recovery_steps") and dispatched \
                and not installed_ok:
            # never interrupted by a second cancel: recovery is what makes a cancel safe
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            recovery = []
            for k, step in enumerate(job["recovery_steps"]):
                _update(root, job_id, phase="recovery", recovery_step=k + 1)
                log.write(f"\n=== recovery: {step}\n".encode())
                rc, problem = _run_step(root, config, step, log)
                recovery.append({"step": step, "exit": rc, "problem": problem})
                if rc != 0:
                    break
        if cancel_flag["set"]:
            state = "cancelled"
            error = ("cancelled by the operator" if dispatched else
                     "cancelled before any step started — nothing was changed")
        elif error:
            state = "failed"
        else:
            state, code = "succeeded", 0
        if recovery is not None:
            ok = all(r["exit"] == 0 for r in recovery) and len(recovery) == len(job["recovery_steps"])
            what = ("the interrupted install was recovered"
                    + (f" and {job['service']} is running again on its previous runtime"
                       if job.get("was_running") else ""))
            error = f"{error} — {what}" if ok else (
                f"{error} — RECOVERY FAILED at '{[r for r in recovery if r['exit']][-1]['step']}': "
                f"{[r for r in recovery if r['exit']][-1]['problem']}")
        _update(root, job_id, state=state, error=error, recovery=recovery,
                finished_at=time.time())
    return 0 if state == "succeeded" else (code or 1)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == "run":
        return _run_job(Path(__file__).resolve().parents[1], argv[1])
    print("usage: python -m suite_control.voice_ops run <job-id>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
