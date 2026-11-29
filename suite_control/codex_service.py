"""`suitectl doctor`: is Codex's shared background service healthy? Added 2026-11-11.

The Codex CLI's terminal UI talks to one managed "app-server daemon" per user, which the Codex
desktop app's updater upgrades and restarts on its own. Two things observed on 2026-11-11 make
every Codex pane die at boot ("failed to load workspace requirements"):

* the RUNNING daemon logged ``Failed to synchronize managed preferences`` when it started, and
  stays stuck until restarted (``codex app-server daemon restart``);
* the CLI and the daemon drift apart (CLI 0.167.0, daemon 0.167.1) because only the daemon
  auto-updates (``codex update`` brings the CLI level).

The observatory repairs the first automatically (agent_observatory/common/codex_service.py, same
markers); doctor only REPORTS both, and adds its section only when there is something to say, so
a healthy (or Codex-free) host prints exactly what it printed before.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

STUCK_LOG_MARKERS = ("Failed to synchronize managed preferences",)  # keep in step with the observatory's
_LOG_TAIL_BYTES = 64 * 1024


def _daemon_log() -> Path:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home / "app-server-daemon" / "daemon.stderr.log"


def _stuck_marker() -> str:
    path = _daemon_log()
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, path.stat().st_size - _LOG_TAIL_BYTES))
            text = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    for line in text.splitlines():
        if any(marker in line for marker in STUCK_LOG_MARKERS):
            return line.strip()[-200:]
    return ""


def service_report(codex_path: str, *, timeout: float = 20.0) -> dict | None:
    """Warnings about the Codex service, or None when there is nothing to report."""
    if not codex_path:
        return None
    try:
        done = subprocess.run([codex_path, "app-server", "daemon", "version"], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=timeout,
                              stdin=subprocess.DEVNULL)
        info = json.loads(done.stdout.strip().splitlines()[-1]) if done.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        info = {}
    if not isinstance(info, dict):
        info = {}
    warnings: list[str] = []
    running = info.get("status") == "running"
    cli, service = str(info.get("cliVersion") or ""), str(info.get("appServerVersion") or "")
    marker = _stuck_marker() if running else ""
    if marker:
        warnings.append("the running Codex service logged a failed start and refuses every Codex "
                        "session ('failed to load workspace requirements'). Fix: codex app-server "
                        "daemon restart (the dashboard also does this automatically)")
    if running and cli and service and cli != service:
        warnings.append(f"Codex CLI {cli} differs from its background service {service}. "
                        "Fix: codex update")
    if not warnings:
        return None
    return {"status": info.get("status") or "unknown", "cli_version": cli,
            "service_version": service, "stuck_log_line": marker, "warnings": warnings}
