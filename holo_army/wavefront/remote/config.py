"""HA-0.11 — wavefront/remote config. Default OFF, loopback-only, fail-closed.

``REMOTE_ENABLED`` is off by default; ``REMOTE_BIND`` MUST stay empty (no ``0.0.0.0`` / non-loopback)
in v1 — a transport is Phase 3 behind a separate security review. ``validate_bind`` is the config
guard that rejects any non-loopback bind so a default build can never open a public listener.
"""
from __future__ import annotations

import os

# Default OFF. Flipping it WITHOUT a built transport makes get_remote_control() RAISE (09 §2/§5) —
# it never fabricates a live remote.
REMOTE_ENABLED = os.environ.get("WAVEFRONT_REMOTE_ENABLED", "0") == "1"

# MUST stay empty in v1 (no socket). If ever set, it must be loopback only — validate_bind enforces it.
REMOTE_BIND = os.environ.get("WAVEFRONT_REMOTE_BIND", "")

# Hosts considered loopback (the only binds a remote build may EVER use; never 0.0.0.0).
_LOOPBACK = {"", "127.0.0.1", "::1", "localhost"}


def is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in _LOOPBACK


def validate_bind(host: str | None = None) -> str:
    """Return the bind host if it is loopback; raise on anything else (e.g. 0.0.0.0).

    Called by any future transport before it binds. A non-loopback bind is rejected at config time
    so the dangerous decision can never be made implicitly.
    """
    host = REMOTE_BIND if host is None else host
    if not is_loopback(host):
        raise ValueError(
            f"WAVEFRONT_REMOTE_BIND={host!r} is not loopback — refusing. A remote build binds "
            f"loopback only (overlay/Tailscale terminates remotely); never 0.0.0.0 (09 §3)."
        )
    return host
