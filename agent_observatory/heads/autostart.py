"""Desktop entries + opt-in autostart (card: never silently enable boot autostart;
it is a user setting in the Station). Written by `agent_observatory/bin/heads install`.

Entries installed:
  holo-head-station.desktop          the launcher (head mode) + a Station action
  hologramchat-url-handler.desktop   hidden handler for x-scheme-handler/hologramchat,
                                     so the Observatory HologramChat tab can activate
                                     the SAME instance in Station mode
  ~/Desktop/HologramChat.desktop     a desktop shortcut beside the Observatory's
All of them carry the LumenCore face icon (assets/hologramchat.png).
The handler passes the URL as ONE argument (%u) to `--activate-url`, which
accepts only hologramchat://station|heads (heads/ipc.py).
"""
from __future__ import annotations

import os
import subprocess

DESKTOP_ID = "holo-head-station"

URL_HANDLER_ID = "hologramchat-url-handler"
# the package's own copy, so the icon resolves wherever the package runs from
ICON_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets",
                         "hologramchat.png")
URL_MIME = "x-scheme-handler/hologramchat"

# The entries run the launcher of the checkout this package was imported from — the repo
# itself, never a copied install (agent_observatory/bin/heads; the old ~/holo-head-station
# copy is retired). StartupWMClass is the windows' X11 class (overlay.py / station.py).
OBS_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(OBS_ROOT, "bin", "heads")


def desktop_entry_text(launcher: str = LAUNCHER) -> str:
    return f"""[Desktop Entry]
Type=Application
Name=HologramChat
GenericName=Talking heads with native voice
Comment=Floating talking heads; the gear opens the HologramChat Station
Exec={launcher}
TryExec={launcher}
Icon={ICON_FILE}
Terminal=false
StartupWMClass=desktop-head
Categories=Utility;
Keywords=hologram;voice;talking head;station;
Actions=station;heads;

[Desktop Action station]
Name=Open HologramChat Station
Exec={launcher} --station

[Desktop Action heads]
Name=Show floating heads
Exec={launcher} --heads
"""


def url_handler_text(launcher: str = LAUNCHER) -> str:
    return f"""[Desktop Entry]
Type=Application
Name=HologramChat link handler
Comment=Opens HologramChat Station from the Observatory HologramChat tab
Exec={launcher} --activate-url %u
TryExec={launcher}
Icon={ICON_FILE}
Terminal=false
NoDisplay=true
MimeType={URL_MIME};
StartupWMClass=desktop-head
"""


def entry_launcher(path: str) -> str:
    """The TryExec of an installed entry ("" when absent/unreadable): which launcher it runs."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("TryExec="):
                    return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def applications_dir() -> str:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "applications")


def install_desktop_entry(launcher: str = LAUNCHER) -> str:
    d = applications_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, DESKTOP_ID + ".desktop")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(desktop_entry_text(launcher))
    os.chmod(path, 0o644)
    try:
        subprocess.run(["update-desktop-database", d], timeout=10,
                       capture_output=True)
    except Exception:
        pass
    return path


def desktop_dir() -> str:
    """The user's desktop folder (``~/Desktop``; ``HEADS_DESKTOP_DIR`` overrides it, so a scratch
    install never writes the operator's real desktop)."""
    return os.environ.get("HEADS_DESKTOP_DIR") or os.path.expanduser("~/Desktop")


def install_desktop_shortcut(launcher: str = LAUNCHER) -> str:
    """The launcher on the desktop too (like the Observatory's), marked trusted so a
    double-click runs it instead of asking. Skipped when there is no ~/Desktop."""
    d = desktop_dir()
    if not os.path.isdir(d):
        return "no ~/Desktop — shortcut skipped"
    path = os.path.join(d, "HologramChat.desktop")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(desktop_entry_text(launcher))
    os.chmod(path, 0o755)
    try:
        subprocess.run(["gio", "set", path, "metadata::trusted", "true"], timeout=10,
                       capture_output=True)
    except Exception:
        pass
    return path


def install_url_handler(launcher: str = LAUNCHER) -> dict:
    """Write the hidden handler entry and make it the user's default for the
    hologramchat: scheme (user-level mimeapps.list via xdg-mime; nothing
    system-wide). Returns what happened so the installer can report it."""
    d = applications_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, URL_HANDLER_ID + ".desktop")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(url_handler_text(launcher))
    os.chmod(path, 0o644)
    out = {"entry": path, "default_set": False, "query": ""}
    try:
        subprocess.run(["update-desktop-database", d], timeout=10,
                       capture_output=True)
        subprocess.run(["xdg-mime", "default", URL_HANDLER_ID + ".desktop", URL_MIME],
                       timeout=10, capture_output=True, check=True)
        q = subprocess.run(["xdg-mime", "query", "default", URL_MIME], timeout=10,
                           capture_output=True, text=True)
        out["query"] = (q.stdout or "").strip()
        out["default_set"] = out["query"] == URL_HANDLER_ID + ".desktop"
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def autostart_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "autostart")


def set_autostart(enabled: bool, launcher: str = LAUNCHER) -> str:
    d = autostart_dir()
    path = os.path.join(d, DESKTOP_ID + ".desktop")
    if enabled:
        os.makedirs(d, exist_ok=True)
        # always THIS checkout's launcher: copying the menu entry would carry a stale Exec
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(desktop_entry_text(launcher))
        return "autostart enabled"
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return "autostart disabled"


def is_autostart() -> bool:
    return os.path.exists(os.path.join(autostart_dir(), DESKTOP_ID + ".desktop"))
