"""Codex's shared background service: recognise it stuck, restart it once, report it.

Added 2026-11-11 (macOS validation). The Codex CLI's terminal UI no longer runs alone: it
connects to ONE managed "app-server daemon" per user (`~/.codex/app-server-control/`), which the
Codex desktop app's updater upgrades and restarts unattended. Observed on 2026-11-11: such a
restart logged

    ERROR codex_app_server: Invalid configuration; using defaults. Failed to synchronize managed preferences

and the daemon stayed in that state. From then on EVERY Codex TUI — dashboard panes, crew and
train roles, the user's own terminal — drew its banner and exited 1 within ~2-10 s with

    Error: account/read failed during TUI bootstrap: account/read failed:
    failed to load workspace requirements: other error (code -32603)

The same config validated cleanly in a fresh process, and Codex's own
`codex app-server daemon restart` cleared it. This module is that remedy, applied narrowly:

* :func:`service_stuck` reads the RUNNING daemon's stderr log for the stuck marker (cheap, used
  before a spawn), and :func:`is_service_crash` recognises the crash text on a dead pane;
* :func:`restart_service` runs the vendor's restart command, at most once per
  :data:`MIN_RESTART_INTERVAL_S` (process-wide, thread-safe), and reports what happened.

Both markers are Codex's own wording; if a future Codex changes them, these checks simply stop
matching and nothing is restarted. Nothing here edits Codex's files or configuration. The restart
briefly reconnects other Codex clients (e.g. the desktop app); it only runs when the service is
already refusing every client.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

#: Written by the daemon at start when it fell back to defaults (the stuck state).
STUCK_LOG_MARKERS = ("Failed to synchronize managed preferences",)
#: Printed by a Codex TUI that the stuck daemon refused (all must appear).
CRASH_MARKERS = ("account/read failed", "failed to load workspace requirements")
MIN_RESTART_INTERVAL_S = 120.0
RESTART_TIMEOUT_S = 90.0
_LOG_TAIL_BYTES = 64 * 1024
REMEDY = "codex app-server daemon restart"

#: Global switch. The observatory test suite turns it off (tests/conftest.py) so no test can
#: restart a developer's real Codex service; the dedicated tests turn it back on.
ENABLED = True

_lock = threading.Lock()
_last_restart = 0.0          # monotonic, for the rate limit
_last_restart_wall = 0.0     # wall clock, to tell a NEW daemon's log from the old one


def enabled() -> bool:
    return bool(ENABLED) and os.environ.get("CODEX_SERVICE_SELF_HEAL", "1") != "0"


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def daemon_log() -> Path:
    return codex_home() / "app-server-daemon" / "daemon.stderr.log"


def service_stuck() -> str:
    """The stuck marker line from the running daemon's log, or '' (also when unreadable)."""
    path = daemon_log()
    try:
        with path.open("rb") as fh:
            size = path.stat().st_size
            fh.seek(max(0, size - _LOG_TAIL_BYTES))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    for line in text.splitlines():
        if any(marker in line for marker in STUCK_LOG_MARKERS):
            return line.strip()[-300:]
    return ""


def is_service_crash(text: str) -> bool:
    """True when a pane's output shows the stuck-service crash (whitespace-insensitive)."""
    flat = " ".join(str(text or "").split())
    return all(marker in flat for marker in CRASH_MARKERS)


def restart_service(codex_bin: str, *, reason: str) -> dict:
    """Run `<codex> app-server daemon restart` unless one ran in the last MIN_RESTART_INTERVAL_S.

    Returns {ok, restarted, detail}. ``ok`` with ``restarted=False`` means a restart happened
    moments ago (another pane hit the same crash) — the caller may retry its own spawn."""
    global _last_restart, _last_restart_wall
    with _lock:
        since = time.monotonic() - _last_restart
        if _last_restart and since < MIN_RESTART_INTERVAL_S:
            return {"ok": True, "restarted": False,
                    "detail": f"Codex service was already restarted {since:.0f}s ago"}
        log.warning("Codex service looks stuck (%s); running: %s app-server daemon restart",
                    reason, codex_bin)
        try:
            done = subprocess.run([codex_bin, "app-server", "daemon", "restart"],
                                  capture_output=True, text=True, encoding="utf-8",
                                  errors="replace", timeout=RESTART_TIMEOUT_S,
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"ok": False, "restarted": False,
                    "detail": f"could not run '{REMEDY}': {exc}"}
        _last_restart = time.monotonic()
        _last_restart_wall = time.time()
        tail = (done.stdout or done.stderr or "").strip().splitlines()[-1:] or [""]
        if done.returncode != 0:
            return {"ok": False, "restarted": False,
                    "detail": f"'{REMEDY}' exited {done.returncode}: {tail[0][:300]}"}
        log.warning("Codex service restarted (%s)", tail[0][:300])
        return {"ok": True, "restarted": True, "detail": "Codex service restarted"}


def heal_if_stuck(codex_bin: str, *, reason: str) -> Optional[dict]:
    """Before a Codex spawn: restart the service only if its log shows the stuck state."""
    if not enabled():
        return None
    marker = service_stuck()
    if not marker:
        return None
    try:
        written = daemon_log().stat().st_mtime
    except OSError:
        written = 0.0
    if _last_restart_wall and written >= _last_restart_wall:
        # The daemon WE restarted logged the same failure: not a one-off. Do not loop restarts.
        return {"ok": False, "restarted": False,
                "detail": ("Codex service is still stuck after a restart (persistent, not a one-off). "
                           f"Run 'codex doctor', then '{REMEDY}' by hand. Daemon log: {marker}")}
    return restart_service(codex_bin, reason=f"{reason}; daemon log: {marker}")


def _reset_for_tests() -> None:
    global _last_restart, _last_restart_wall
    with _lock:
        _last_restart = 0.0
        _last_restart_wall = 0.0
