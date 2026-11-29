"""api.head_station — read-only status of the floating heads (HologramChat, ``heads/``).

The HologramChat product is the Observatory's own native desktop app, run straight
from this checkout (``agent_observatory/bin/heads``; no installed copy since
2026-10-25). The web stays the control surface that tells the operator whether it
is set up and up, so this module answers these questions and mutates nothing:

  * is it set up (this checkout's launcher + runtime modules present, hashes, and
    the menu entry + link handler run THIS launcher)?
  * is an instance running right now?  (the app's own flock holder pid) and from
    where — its command line and the package directory it imported
  * where are its settings / autostart entry, and what does its config say about
    the microphone selection (the app never changes the system — card §2)?
  * how do you start it? (The browser HologramChat it used to offer as a rollback was
    retired on 2026-10-30 — there is no web conversation surface to roll back to.)
  * which presentation is on screen (head mode / Station mode), whether the
    hologramchat: link handler is registered, and whether a specific
    HologramChat-tab click (its `nonce`) really reached the running app?

The HologramChat nav tab activates the desktop app through the browser's own
`hologramchat://station?nonce=…` link handling (user-initiated, OS handler,
single-instance IPC inside the app). This module never launches anything: it
only reads what the app published, so the tab can tell "activated" from
"the browser did not hand the link over" honestly. (Restarting the app is
POST /api/heads/restart in api/heads.py, not here.)

Only local file reads + a process liveness check (psutil). No subprocess, no writes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re

import psutil
from fastapi import APIRouter

from heads import autostart as heads_autostart
from heads import config as heads_config
from heads.platform import native_status
from observatory.platform import pid_alive

log = logging.getLogger("observatory.head_station")

head_station_router = APIRouter()

# Every path comes from the heads package itself (one definition, no drift).
APP_HOME = heads_autostart.OBS_ROOT                  # the package lives in this checkout
PACKAGE_DIR = os.path.join(APP_HOME, "heads")
LAUNCHER = heads_autostart.LAUNCHER
DESKTOP_ENTRY = os.path.join(heads_autostart.applications_dir(),
                             heads_autostart.DESKTOP_ID + ".desktop")
AUTOSTART = os.path.join(heads_autostart.autostart_dir(),
                         heads_autostart.DESKTOP_ID + ".desktop")
CONFIG_PATH = heads_config.config_path()
LOCK_PATH = os.path.join(heads_config.state_dir(), "instance.lock")
PRESENTATION_PATH = os.path.join(heads_config.state_dir(), "presentation.json")
LOG_PATH = heads_config.log_path()
URL_HANDLER_ID = heads_autostart.URL_HANDLER_ID + ".desktop"
URL_HANDLER_ENTRY = os.path.join(heads_autostart.applications_dir(), URL_HANDLER_ID)
URL_MIME = "x-scheme-handler/hologramchat"
MIMEAPPS_FILES = (os.path.expanduser("~/.config/mimeapps.list"),
                  os.path.expanduser("~/.local/share/applications/mimeapps.list"))
ACTIVATION_URL = "hologramchat://station"
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
RUNTIME_MODULES = ("app", "audio", "autostart", "backends", "config", "controller", "ctl",
                   "devices", "head_controls", "hotkeys", "ipc", "motion", "overlay",
                   "screens", "selftest", "session", "station", "station_chat",
                   "station_head", "station_lane", "station_widgets", "themes",
                   "timing", "transcript", "voice_loop")


def _read_text(path: str, limit: int = 4096) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except Exception:
        return ""


def _sha256_12(path: str) -> str:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()[:12]
    except Exception:
        return ""


def _pid_alive(pid: int) -> bool:
    return pid_alive(pid)


def _running_pid() -> int:
    """The app writes its pid into the instance lock it holds (app.py
    SingleInstance); the flock itself is released with the process, so a dead
    holder means no instance is running."""
    txt = _read_text(LOCK_PATH, 32).strip()
    try:
        pid = int(txt.split()[0])
    except (ValueError, IndexError):
        return 0
    return pid if _pid_alive(pid) else 0


def _config_view() -> dict:
    raw = _read_text(CONFIG_PATH, 65536)
    if not raw:
        return {"exists": False}
    try:
        d = json.loads(raw)
    except Exception:
        return {"exists": True, "error": "config unreadable"}
    a = d.get("audio") or {}
    lanes = d.get("lanes") or {}
    return {
        "exists": True,
        "input_device": a.get("input_device") or "",
        "input_label": a.get("input_label") or "",
        "allow_test_input": bool(a.get("allow_test_input")),
        "output_device": a.get("output_device") or "",
        "silence_ms": a.get("silence_ms"),
        "mute_all": bool(a.get("mute_all")),
        "local_backend": (d.get("local") or {}).get("backend") or "auto",
        "local_model": (d.get("local") or {}).get("model") or "",
        "second_head_visible": bool((lanes.get("local_llm") or {}).get("visible")),
        "hotkey_ptt": ((d.get("hotkeys") or {}).get("ptt") or {}).get("accel") or "",
        "hotkey_channel": ((d.get("hotkeys") or {}).get("channel") or {}).get("accel") or "",
    }


def _entry_launcher(path: str) -> str:
    """Which launcher an installed desktop entry runs (its TryExec), "" when absent."""
    for line in _read_text(path, 8192).splitlines():
        if line.startswith("TryExec="):
            return line.split("=", 1)[1].strip()
    return ""


def _process(pid: int) -> dict:
    """The running instance's command line (psutil — /proc on Linux; read-only)."""
    if not pid:
        return {}
    try:
        argv = psutil.Process(pid).cmdline()
    except (psutil.Error, OSError, RuntimeError):
        argv = []
    # psutil decodes argv with surrogateescape; a lone surrogate would 500 the JSON encoder,
    # so it is replaced exactly as the old errors="replace" /proc read did.
    return {"cmdline": [a.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
                        for a in argv if a]}


def _url_handler() -> dict:
    """Is the hologramchat: scheme bound to our handler entry? (user mimeapps)"""
    default = ""
    for path in MIMEAPPS_FILES:
        section = ""
        for line in _read_text(path, 65536).splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                section = line
                continue
            if section == "[Default Applications]" and line.startswith(URL_MIME + "="):
                default = line.split("=", 1)[1].split(";")[0].strip()
                break
        if default:
            break
    entry = os.path.exists(URL_HANDLER_ENTRY)
    runs = _entry_launcher(URL_HANDLER_ENTRY)
    return {"entry_installed": entry, "default_handler": default, "runs": runs,
            "runs_this_checkout": runs == LAUNCHER,
            "registered": entry and default == URL_HANDLER_ID and runs == LAUNCHER,
            "scheme": "hologramchat", "activation_url": ACTIVATION_URL}


def _presentation(pid: int) -> dict:
    """What the running instance says is on screen (its own atomic file)."""
    if not pid:
        return {}
    try:
        d = json.loads(_read_text(PRESENTATION_PATH, 65536) or "{}")
    except Exception:
        return {}
    if int(d.get("pid") or 0) != pid:
        return {}          # left over from an earlier process
    act = d.get("activation") or {}
    return {
        "mode": d.get("mode") if d.get("mode") in ("heads", "station") else "",
        "station_mapped": bool(d.get("station_mapped")),
        "station_iconified": bool(d.get("station_iconified")),
        "floaters_mapped": [str(x) for x in (d.get("floaters_mapped") or [])][:2],
        "visible_lanes": [str(x) for x in (d.get("visible_lanes") or [])][:2],
        "package": str(d.get("package") or ""),
        "activation": {"cmd": str(act.get("cmd") or ""),
                       "source": str(act.get("source") or ""),
                       "nonce": str(act.get("nonce") or ""),
                       "at": act.get("at")},
        "updated_at": d.get("updated_at"),
    }


def status(nonce: str = "") -> dict:
    """Plain dict for the activation page, the nav tab and Settings."""
    native = native_status()
    if native is not None:
        # Changed 2026-11-11: macOS native client (heads/platform). Same nonce rules and
        # shared keys as below; "confirmed" additionally needs the native Station window
        # to report itself on screen, not just the mode switch.
        nonce = nonce if isinstance(nonce, str) and NONCE_RE.match(nonce or "") else ""
        presentation = native.get("presentation") or {}
        native["activation"] = {"nonce": nonce, "confirmed": bool(
            nonce and (presentation.get("activation") or {}).get("nonce") == nonce
            and presentation.get("mode") == "station" and presentation.get("station_mapped"))}
        native["config"] = _config_view()
        native["retired_browser_mode"] = _RETIRED_BROWSER_MODE
        return native
    present = os.path.exists(LAUNCHER) and os.path.isdir(PACKAGE_DIR)
    entry_runs = _entry_launcher(DESKTOP_ENTRY)
    # "installed" = runnable from this checkout AND the menu entry runs this checkout's launcher
    installed = present and entry_runs == LAUNCHER
    modules = []
    if present:
        for name in RUNTIME_MODULES:
            path = os.path.join(PACKAGE_DIR, name + ".py")
            modules.append({"module": name, "present": os.path.exists(path),
                            "sha256_12": _sha256_12(path) if os.path.exists(path) else ""})
    missing = [m["module"] for m in modules if not m["present"]]
    nonce = nonce if isinstance(nonce, str) and NONCE_RE.match(nonce or "") else ""
    pid = _running_pid()
    presentation = _presentation(pid)
    return {
        "ok": True,
        "installed": installed,
        "app_home": APP_HOME,
        "package_dir": PACKAGE_DIR,
        "launcher": LAUNCHER if present else "",
        "desktop_entry": os.path.exists(DESKTOP_ENTRY),
        "desktop_entry_runs": entry_runs,
        "autostart_on": os.path.exists(AUTOSTART),
        "running": bool(pid),
        "pid": pid,
        "process": _process(pid),
        "runs_this_checkout": bool(presentation.get("package")
                                   and presentation.get("package") == PACKAGE_DIR),
        "presentation": presentation,
        "url_handler": _url_handler(),
        "activation": {"nonce": nonce, "confirmed": bool(
            nonce and (presentation.get("activation") or {}).get("nonce") == nonce
            and presentation.get("mode") == "station")},
        "runtime_modules": modules,
        "runtime_modules_missing": missing,
        "config_path": CONFIG_PATH,
        "log_path": LOG_PATH,
        "config": _config_view(),
        "launch_command": f"{LAUNCHER} --station",
        "restart_command": f"{LAUNCHER} restart",
        "install_command": f"{LAUNCHER} install",
        "retired_browser_mode": _RETIRED_BROWSER_MODE,
    }


_RETIRED_BROWSER_MODE = {
    "retired_at": "2026-10-30",
    "note": ("The browser HologramChat (/talk?mode=web, holo.talk_mode=web, "
             "HOLO_TALK_MODE=web) was retired; all of them land on the desktop "
             "activation page. Conversation, microphone and playback belong to the "
             "desktop app."),
}


@head_station_router.get("/api/head_station/status")
async def api_head_station_status(nonce: str = ""):
    return status(nonce)
