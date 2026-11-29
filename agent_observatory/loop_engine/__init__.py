"""Cli_loop_Engine — keep enrolled live agent panes alive.

A sibling of ``observatory/`` (like ``recorder/`` and ``operator_settings/``) so the read-only
self-check stays scoped to passive observer code and the engine's own writes (per-pane state +
incident log) stay isolated. The engine watches the panes the live page lists, detects the ones that
have gone inactive because of an error / limit / long delay, and — only when every gate passes —
types ONE allowlisted word (default ``continue``) to wake them.

Layering (one job per file; the dependency arrow points INTO the pure core, never out of it):

  PURE CORE   — no I/O, the testable brain:
      models.py decisions.py patterns.py matcher.py timeparse.py
      scheduler.py native_retry.py safety.py enrollment.py supervisor.py
  I/O SHELL   — thin impure adapters:
      runner.py watcher.py sender.py settings.py
  PERSISTENCE — sibling-isolated writers:
      state_store.py incidents.py

See ``Cli loop engine/ARCHITECTURE.md`` for the full design.
"""
from __future__ import annotations
