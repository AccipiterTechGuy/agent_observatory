"""observatory.voice_status — READ-ONLY probe of the external voice-in tools.

Powers ``GET /api/voice/status`` so the HoloChat page shows a hidden installer badge when a
tool the voice-in path needs is missing. STRICTLY read-only — it must pass the startup AST
self-check (``app._scan_ast_for_mutation``), so it uses NO subprocess, NO ``shutil`` (incl.
``shutil.which``), NO write-mode ``open``, NO ``os`` mutation. Detection is stdlib reads only:

  * binary on $PATH  -> walk ``os.environ['PATH']`` + ``os.path.isfile`` + ``os.access(X_OK)``
    (a read-only stand-in for ``shutil.which``, ``%PATHEXT%``-aware like it, so Windows finds
    ``ffmpeg.exe``);
  * service reachable -> ``urllib.request.urlopen`` with a SUB-SECOND timeout, run off the
    event loop via ``asyncio.to_thread`` so a stalled socket can never block / hang;
  * OS + package manager -> ``platform.system()`` + read ``/etc/os-release`` (ID / ID_LIKE).

Install commands for the MISSING tools are read (read-only) from ``install/voice_deps.json`` so
the badge can drive the existing gated paste-to-terminal (``open_paste``): the browser only ever
echoes back a preset KEY, never a command string. Degrades to "all missing" — never raises.

The commands are the detected OS's own: the POSIX presets (``systemctl --user``, a
``bin/pip`` venv, ``bash run_sidecar.sh``) never reach Windows, which gets the cross-platform
``suitectl.py install`` + ``start`` pair for THIS checkout instead, in the syntax of its shell
(PowerShell 5.1), copy-only — never pasted.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import socket
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple

_PKG_ROOT = Path(__file__).resolve().parent.parent
_DEPS_FILE = _PKG_ROOT / "install" / "voice_deps.json"
_VOICE_DIR = _PKG_ROOT / "voice"
_VTT_DIR = _PKG_ROOT.parent / "video_transformation_to_text"

# Loopback service probes (the VTT server exposes /health — NOT /status; confirmed live).
# Defaults are the V2 port namespace; env overrides when the suite launcher is driving us.
_VTT_PORT = os.environ.get("VTT_PORT", "8177")
_STT_PORT = os.environ.get("STT_PORT", "8178")
_VTT_URL = f"http://127.0.0.1:{_VTT_PORT}/health"     # the Parakeet/VTT transcription service
_STT_URL = f"http://127.0.0.1:{_STT_PORT}/health"     # our STT sidecar (P2b) — outside the observer
_PROBE_TIMEOUT_S = 0.4                          # SUB-SECOND, per the read-only/no-hang constraint
_FFMPEG_BIN = "ffmpeg"
# The tools voice-in actually REQUIRES (drive the badge + readiness). ffmpeg is optional — the
# VTT service bundles its own decoder (PyAV — vtt/audio_decode.py), so it is reported but not required.
_REQUIRED = ("vtt", "stt")

_PKG_MGR_BY_ID = {
    "debian": "apt", "ubuntu": "apt", "linuxmint": "apt", "pop": "apt", "raspbian": "apt",
    "fedora": "dnf", "rhel": "dnf", "centos": "dnf", "rocky": "dnf", "almalinux": "dnf",
    "arch": "pacman", "manjaro": "pacman", "endeavouros": "pacman",
    "opensuse": "zypper", "opensuse-leap": "zypper", "opensuse-tumbleweed": "zypper",
    "alpine": "apk",
}
_PKG_MGR_BY_LIKE = {"debian": "apt", "ubuntu": "apt", "fedora": "dnf", "rhel": "dnf",
                    "arch": "pacman", "suse": "zypper"}


def _which(binary: str) -> bool:
    """True if ``binary`` is an executable file on $PATH. Read-only; NO ``shutil.which``
    (blanket-banned by the self-check) and NO subprocess — we walk $PATH ourselves.

    Windows finds ``ffmpeg`` as ``ffmpeg.exe``: as ``shutil.which`` does, a name without a
    ``%PATHEXT%`` extension is tried with each one (never bare — every file passes X_OK there).
    PATHEXT is unset on Linux and macOS, so there only the bare name is tried."""
    pathext = [e for e in (os.environ.get("PATHEXT") or "").split(os.pathsep) if e]
    if not pathext or any(binary.lower().endswith(e.lower()) for e in pathext):
        exts = [""]
    else:
        exts = pathext
    for d in (os.environ.get("PATH", "") or "").split(os.pathsep):
        if not d:
            continue
        for ext in exts:
            cand = os.path.join(d, binary + ext)
            try:
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    return True
            except OSError:
                continue
    return False


def _http_ok(url: str, timeout: float = _PROBE_TIMEOUT_S) -> bool:
    """True if a GET to ``url`` gets ANY HTTP response within ``timeout`` — reachability only
    (a 4xx/5xx still means something is listening). Connect-refused / DNS / timeout => False.
    Pure stdlib urllib (no subprocess); the caller runs this inside ``asyncio.to_thread``."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 600
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, socket.timeout, OSError):
        return False
    except Exception:
        return False


def _read_os_release() -> Dict[str, str]:
    """Parse /etc/os-release into KEY->value (quotes stripped). Read-only ``open(...,'r')``;
    returns {} if absent/unreadable (e.g. macOS has no such file)."""
    data: Dict[str, str] = {}
    try:
        with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                data[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return {}
    return data


def _detect_os() -> Tuple[str, str]:
    """(os_label, pkg_mgr). platform.system() first (covers macOS/Windows), then ID / ID_LIKE
    from /etc/os-release for the Linux distro family -> the installer's package manager."""
    sysname = platform.system()
    if sysname == "Darwin":
        return ("macos", "brew")
    if sysname == "Windows":
        return ("windows", "winget")
    rel = _read_os_release()
    osid = (rel.get("ID") or "").lower()
    pkg = _PKG_MGR_BY_ID.get(osid, "")
    if not pkg:
        for fam in (rel.get("ID_LIKE") or "").lower().split():
            if fam in _PKG_MGR_BY_LIKE:
                pkg = _PKG_MGR_BY_LIKE[fam]
                break
    return (osid or "linux", pkg)


def _load_deps() -> dict:
    """Read install/voice_deps.json (read-only). {} if missing/unreadable/malformed."""
    try:
        with open(_DEPS_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _sidecar_install_cmd() -> str:
    """Display/copy command for THIS checkout's sidecar venv, matching actions._PASTE_PRESETS
    (paths joined with the OS separator, as actions joins them)."""
    v = str(_VOICE_DIR)
    venv = os.path.join(v, ".venv")
    return (
        f"python3 -m venv {venv} && "
        f"{os.path.join(venv, 'bin', 'pip')} install -r {os.path.join(v, 'requirements.txt')} && "
        f"bash {os.path.join(v, 'run_sidecar.sh')}"
    )


def _vtt_install_cmd() -> str:
    """Display/copy command for THIS checkout's VTT service, matching actions._PASTE_PRESETS."""
    return (
        "systemctl --user enable --now vtt-transcript-v2.service 2>/dev/null || "
        f"(cd {_VTT_DIR} && "
        f".venv/bin/python -m vtt.server --host 127.0.0.1 --port {_VTT_PORT})"
    )


#: The suitectl tier + service that set each voice tool up on ANY OS (``suitectl.py install``
#: builds the venv with the OS's own layout, ``start`` launches it) — the Windows hint, where the
#: Linux presets (systemd, ``bin/pip``, a bash script) cannot run.
_SUITECTL_SETUP = {"vtt": ("voice-in", "vtt"), "stt": ("voice", "sidecar")}


def _suitectl_setup_cmd(key: str) -> str:
    """Display/copy command that installs + starts tool ``key`` from THIS checkout's suitectl.

    PowerShell syntax — the shell a Windows shell pane opens (``config._SHELL_ARGV_BY_OS``:
    ``powershell.exe``, i.e. Windows PowerShell 5.1). That shell has no ``&&`` (PowerShell 7
    added it), so the start runs under ``if ($?)``: only when the install succeeded. The path is
    single-quoted — literal in PowerShell, no ``$`` interpolation — with any ``'`` doubled."""
    tier, service = _SUITECTL_SETUP[key]
    suitectl = os.path.join(str(_PKG_ROOT.parent), "suitectl.py").replace("'", "''")
    return (f"python '{suitectl}' install --tier {tier}; "
            f"if ($?) {{ python '{suitectl}' start {service} }}")


def _install_for(dep: dict, pkg_mgr: str, key: str = "") -> dict:
    """The {preset, cmd, copy_only} install entry for a tool under the detected pkg_mgr,
    falling back to a 'default' entry. {} if none. For the sidecar/VTT presets the cmd is
    re-derived from THIS checkout's location so the display never carries a stale abs path —
    on Windows (``winget``) as the suitectl pair, copy-only (the paste presets are POSIX)."""
    inst = (dep or {}).get("install") or {}
    out = dict(inst.get(pkg_mgr) or inst.get("default") or {})
    if pkg_mgr == "winget" and key in _SUITECTL_SETUP:
        out.update(preset=None, cmd=_suitectl_setup_cmd(key), copy_only=True)
    elif key == "stt" and out.get("preset") == "make_sidecar_venv":
        out["cmd"] = _sidecar_install_cmd()
    elif key == "vtt" and out.get("preset") == "start_vtt_service":
        out["cmd"] = _vtt_install_cmd()
    return out


async def voice_status() -> dict:
    """Read-only status of the voice-in tools for ``GET /api/voice/status``.

    Returns ``{ready, missing, os, pkg_mgr, tools:[{key,label,present,optional,needs_sudo,
    install?}]}``. ``missing`` (and ``ready``) count only the REQUIRED tools (vtt + stt);
    ffmpeg is reported but optional. Network probes run concurrently off the event loop with a
    sub-second timeout. Never raises (degrades to all-missing so the badge simply shows)."""
    os_name, pkg_mgr = _detect_os()
    have_ffmpeg = _which(_FFMPEG_BIN)
    try:
        have_vtt, have_stt = await asyncio.gather(
            asyncio.to_thread(_http_ok, _VTT_URL, _PROBE_TIMEOUT_S),
            asyncio.to_thread(_http_ok, _STT_URL, _PROBE_TIMEOUT_S),
        )
    except Exception:
        have_vtt = have_stt = False

    present = {"ffmpeg": have_ffmpeg, "vtt": have_vtt, "stt": have_stt}
    deps = _load_deps()
    by_key = {t.get("key"): t for t in (deps.get("tools") or []) if isinstance(t, dict)}

    tools: List[dict] = []
    missing: List[str] = []
    for key in ("ffmpeg", "vtt", "stt"):
        dep = by_key.get(key, {})
        is_present = present[key]
        optional = (key not in _REQUIRED)
        entry = {"key": key, "label": dep.get("label", key), "present": is_present,
                 "optional": optional, "needs_sudo": bool(dep.get("needs_sudo", False))}
        if not is_present:
            if not optional:
                missing.append(key)
            entry["install"] = _install_for(dep, pkg_mgr, key)
        tools.append(entry)

    return {"ready": not missing, "missing": missing, "os": os_name, "pkg_mgr": pkg_mgr,
            "tools": tools}
