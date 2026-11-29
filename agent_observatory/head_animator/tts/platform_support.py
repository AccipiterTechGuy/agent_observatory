"""Platform-honesty helpers for the Chatterbox TTS stage — importable WITHOUT torch.

server.py (device pick, offline fail-fast) and client.py (Rhubarb lookup) share these.
Deliberately torch-free at import time so the suite's unit tests can exercise every
branch from a venv with no GPU stack (the observatory venv has neither torch nor CUDA).
"""

from __future__ import annotations

import os
import platform
from pathlib import Path

INSTALL_HINT = "run: python suitectl.py install --tier gpu-tts"

# The documented escape hatch: the runtime is spawned offline (HF_HUB_OFFLINE=1,
# suite_control/config.py), and this env var is the operator's explicit opt-back-in
# to online model fetches. suite_control/manager.py lifts the offline vars from the
# spawned service env when it is set.
ONLINE_ENV = "CHATTERBOX_ONLINE"

_TRUTHY = {"1", "true", "yes", "on"}


class OfflineCacheMissError(RuntimeError):
    """The offline runtime found no usable local weights — startup must refuse.

    Distinct from RuntimeError so the server can crash startup for exactly this case
    (the honest fail-fast) without also crashing on unrelated load errors (e.g. a CUDA
    OOM online), which keep their lazy-load-later behaviour.
    """


def pick_device(torch_mod, system: str | None = None) -> tuple[str, str | None]:
    """cuda -> mps -> cpu, claiming only what the platform can honestly deliver.

    mps is claimed ONLY on macOS AND when torch.backends.mps.is_available() — it is
    expected-ok-untested until real Apple hardware proof (P5). On mps,
    PYTORCH_ENABLE_MPS_FALLBACK=1 is exported (before any generation runs) so ops MPS
    does not implement fall back to CPU instead of crashing.
    Returns (device, warning-or-None); the cpu warning is the honest RTF story.
    """
    system = system or platform.system()
    if torch_mod.cuda.is_available():
        return "cuda", None
    mps = getattr(getattr(torch_mod, "backends", None), "mps", None)
    if system == "Darwin" and mps is not None and mps.is_available():
        os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
        return "mps", None
    return "cpu", ("no GPU available — synthesis on CPU runs far slower than real time "
                   "(RTF << 1): expect many seconds of compute per second of audio")


def runtime_offline(environ=os.environ) -> bool:
    """True when the runtime must not download models (the default the suite spawns).

    ``CHATTERBOX_ONLINE=1`` wins over ``HF_HUB_OFFLINE`` for a standalone
    ``python server.py`` run; under suitectl the manager already lifts the offline
    vars from the spawned env when the escape hatch is set.
    """
    if str(environ.get(ONLINE_ENV, "")).strip().lower() in _TRUTHY:
        return False
    return str(environ.get("HF_HUB_OFFLINE", "")).strip().lower() in _TRUTHY


class DeviceLoadError(RuntimeError):
    """The weights are there, the DEVICE could not take them (CUDA out of memory, a broken
    CUDA context). Reported as itself — never as a cache miss that sends the operator to
    reinstall perfectly good weights (seen 2026-10-30: the router's model held the GPU)."""


def is_device_error(cause: BaseException) -> bool:
    name = type(cause).__name__
    text = str(cause).lower()
    return (name in ("OutOfMemoryError", "AcceleratorError")
            or "out of memory" in text or "cuda error" in text
            or "no kernel image" in text)


def device_load_error(model: str, device: str, cause: Exception) -> DeviceLoadError:
    return DeviceLoadError(
        f"chatterbox model '{model}' could not be loaded onto {device}: {cause}. The weights "
        f"are installed — the device is the problem. Free the GPU (another process may hold "
        f"its memory), or run Chatterbox on CPU (much slower) by starting it with "
        f"CUDA_VISIBLE_DEVICES= (for example in .suite.local.env)."
    )


def offline_load_error(model: str, cause: Exception) -> OfflineCacheMissError:
    """The honest startup refusal: name the fix, never silently download GBs."""
    return OfflineCacheMissError(
        f"chatterbox model '{model}' could not be loaded from the local cache while the "
        f"runtime is offline (HF_HUB_OFFLINE=1): the weights are missing or incomplete. "
        f"{INSTALL_HINT} — or set {ONLINE_ENV}=1 to explicitly allow an online fetch. "
        f"Underlying error: {cause}"
    )


# --------------------------------------------------------------------------- rhubarb

RHUBARB_VERSION = "1.14.0"

# The Rhubarb Lip Sync builds this suite provisions (tts/install.sh). Upstream also
# publishes macOS/Windows zips, but without published checksums — until those can be
# wired through suite_control/download.py with verifiable hashes, only Linux/x86_64
# ships a binary and every other platform/arch is reported explicitly unsupported
# (ledger #16: an honest report beats a path error).
_RHUBARB_BUILDS = {
    ("linux", "x86_64"): Path(f"Rhubarb-Lip-Sync-{RHUBARB_VERSION}-Linux") / "rhubarb",
}

_ARCH_ALIASES = {"amd64": "x86_64"}   # Windows/BSD report amd64 for the same silicon


def _repo_root() -> Path:
    # platform_support.py lives at <root>/agent_observatory/head_animator/tts/
    return Path(__file__).resolve().parents[3]


def rhubarb_lookup(environ=os.environ, system: str | None = None,
                   machine: str | None = None) -> tuple[Path | None, str]:
    """Resolve the Rhubarb binary OS/arch-honestly.

    Returns ``(path, "")`` when this platform has a provisioned build — the file may
    still be absent on disk, which is an install problem the caller reports separately
    — or ``(None, reason)`` when the platform/arch has no build at all, so lip-sync
    must degrade gracefully instead of dying on a path that could never exist.
    ``RHUBARB_BIN`` overrides everything: the operator said so.
    """
    override = environ.get("RHUBARB_BIN")
    if override:
        return Path(override), ""
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    arch = _ARCH_ALIASES.get(machine, machine)
    build = _RHUBARB_BUILDS.get((system, arch))
    if build is None:
        return None, (
            f"rhubarb: unsupported on {system}/{arch} — mouth cues are skipped and lip-sync "
            f"degrades gracefully; only linux/x86_64 ships a provisioned binary today "
            f"(RHUBARB_BIN overrides if you have your own build)"
        )
    tools = Path(environ.get("TOOLS_DIR") or _repo_root() / "tools")
    return tools / build, ""
