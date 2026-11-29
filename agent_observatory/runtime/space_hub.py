"""Public, read-only discovery seam for the separately packaged Space Hub.

The paid add-on is deliberately not a Python plugin.  Its presence is represented by one definite
on-disk marker, its running product is reached over loopback HTTP, and live pane ownership is read
from status files the add-on writes.  Nothing in this module imports or loads add-on code.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


_PACKAGE_ROOT = Path(__file__).resolve().parent.parent
SPACE_HUB_MARKER = _PACKAGE_ROOT / "space_hub" / "Spaceship HUD.dc.html"
SPACE_HUB_STATUS = SPACE_HUB_MARKER.with_name("status.json")
SPACE_HUB_URL = "http://127.0.0.1:8787"


def space_hub_present() -> bool:
    """Return current packaging state; deliberately re-check on every render/click."""
    try:
        return SPACE_HUB_MARKER.is_file()
    except OSError:
        return False


def space_hub_install_root() -> Path:
    """On-disk root of the add-on, derived from the marker (never imports add-on code)."""
    return SPACE_HUB_MARKER.parent


def space_hub_hubctl() -> Path:
    """Path to the add-on's own CLI; callers may spawn it as a subprocess, never import it."""
    return space_hub_install_root() / "bin" / "hubctl"


def space_hub_start_spawn() -> tuple[list[str], Path]:
    """Return ``(argv, cwd)`` that starts the bridge in its own process, on this OS.

    ``bin/hubctl`` is an ``sh`` script, which Windows cannot exec (WinError 193), so Windows runs
    the module that script wraps.  Either way the add-on stays behind a process boundary.
    """
    if sys.platform == "win32":
        return [sys.executable, "-m", "engines.common.hubctl", "serve", "start"], space_hub_install_root()
    return [str(space_hub_hubctl()), "serve", "start"], space_hub_install_root().parent


def space_hub_start_command() -> str:
    """The command an operator types to start the bridge, from the Agent Observatory directory."""
    if sys.platform == "win32":
        return "cd space_hub; python -m engines.common.hubctl serve start"  # PowerShell
    return "space_hub/bin/hubctl serve start"


def space_hub_live_pane_ids() -> list[str]:
    """Return pane ids registered to every live Space Hub loadout.

    This is deliberately a narrow file-reading seam: public code reads the status files the
    separately packaged add-on writes, but never imports or loads add-on Python.  The top-level
    status points directly at each live run, so this reads at most one file plus one per live
    loadout and never enumerates run history.

    Malformed, missing, dangling, or escaping run pointers are ignored.  One bad live run does not
    hide panes from another valid live run, and an unavailable add-on is the ordinary empty case.
    """
    try:
        hub_root = SPACE_HUB_STATUS.parent.resolve()
        top_level = json.loads(SPACE_HUB_STATUS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - discovery must never break the terminal polling path
        return []
    if not isinstance(top_level, dict):
        return []

    pane_ids: list[str] = []
    for loadout in top_level.values():
        try:
            run = loadout.get("run") if isinstance(loadout, dict) else None
            if not isinstance(run, dict) or run.get("state") != "live":
                continue
            run_dir = run.get("dir")
            if not isinstance(run_dir, str) or not run_dir:
                continue
            run_status = (hub_root / run_dir / "status.json").resolve()
            if not run_status.is_relative_to(hub_root):
                continue
            data = json.loads(run_status.read_text(encoding="utf-8"))
            nodes = data.get("nodes") if isinstance(data, dict) else None
            if not isinstance(nodes, dict):
                continue
            for node in nodes.values():
                pane_id = node.get("pane_id") if isinstance(node, dict) else None
                if isinstance(pane_id, str) and pane_id:
                    pane_ids.append(pane_id)
        except Exception:  # noqa: BLE001 - a malformed run must not hide other live runs
            continue
    return pane_ids
