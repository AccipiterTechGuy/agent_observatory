"""line_mirror — this server's model of each pane's UNSENT terminal line (read-only, in memory).

WHY. A HologramChat Station send must never be appended to a draft the operator is typing in the
terminal (2026-10-24 incident: ``it says error idk whyHello?`` — a terminal draft plus Station
dictation submitted as ONE mixed line, rightly quarantined, so the reply was never spoken). The
authority on the line is ptyd's input ledger, and ptyd now exposes it (``pending_chars`` /
``pending_sources`` on ``input_log``, ``line_guard`` on writes) — but only after ptyd restarts,
and a running ptyd is never restarted to land a desktop change.

So this module keeps the SAME model here, with the SAME code: ptyd's ``InputLedger`` (pure
stdlib, no I/O), fed by the two doors this server owns:

  * every keystroke the ``/ws/{sid}`` terminal relay forwards (``direct_terminal``), and
  * every write ``observatory.actions`` makes (its declared source, or none = machine).

Only the pending line is used; this mirror commits nothing and records nothing durable. Its known
limits are stated, not hidden: input that reaches ptyd through another door is not seen, a server
restart starts empty, and a CLI that clears its own composer (claude's Esc Esc) leaves a stale
pending line — the send route then REFUSES (it never clears a line itself) and asks the operator
to clear it in the terminal. A pane this server has not seen typing for is UNKNOWN, not empty.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading

_HERE = os.path.dirname(os.path.abspath(__file__))
_LEDGER_PATH = os.path.normpath(os.path.join(_HERE, "..", "..", "pty_terminal", "ptyd",
                                             "input_ledger.py"))
DIRECT = "direct_terminal"
MAX_PANES = 256

_lock = threading.Lock()
_lines: dict = {}
_ledger_mod = None


def _ledger_class():
    """ptyd's InputLedger, loaded by path (the observatory does not import ptyd as a package)."""
    global _ledger_mod
    if _ledger_mod is None:
        name = "_ptyd_input_ledger_mirror"
        spec = importlib.util.spec_from_file_location(name, _LEDGER_PATH)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod            # its dataclasses resolve their module by name
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop(name, None)
            raise
        _ledger_mod = mod
    return _ledger_mod.InputLedger


def available() -> bool:
    try:
        _ledger_class()
        return True
    except Exception:  # noqa: BLE001 — no mirror means "unknown", never "empty"
        return False


def feed(pane_id: str, data: bytes, source: str | None = None, *, atomic: bool = False) -> None:
    """Mirror one write that reached the pane. Never raises into a write path."""
    if not data:
        return
    try:
        cls = _ledger_class()
    except Exception:  # noqa: BLE001
        return
    key = str(pane_id)
    with _lock:
        led = _lines.get(key)
        if led is None:
            if len(_lines) >= MAX_PANES:
                _lines.pop(next(iter(_lines)))
            led = _lines[key] = cls(cap=1)
        try:
            led.assemble(data, source, atomic=atomic)
        except Exception:  # noqa: BLE001
            pass


def pending(pane_id: str) -> dict | None:
    """``{pending_chars, pending_sources, preview}`` for the pane's unsent line, or ``None`` when
    this server has never seen input for it (unknown is not the same as empty)."""
    with _lock:
        led = _lines.get(str(pane_id))
        if led is None:
            return None
        text = led.pending()
        srcs = list(led.pending_sources()) if hasattr(led, "pending_sources") else []
    body = text.strip(" \t\r\n")
    return {"pending_chars": len(body), "pending_sources": srcs,
            "preview": body[-80:]}


def mark_empty(pane_id: str) -> None:
    """The pane's composer was read and is visibly EMPTY: from now on the line is known
    (empty) and every later keystroke through the relay or this server is tracked."""
    try:
        cls = _ledger_class()
    except Exception:  # noqa: BLE001
        return
    with _lock:
        if str(pane_id) not in _lines:
            if len(_lines) >= MAX_PANES:
                _lines.pop(next(iter(_lines)))
            _lines[str(pane_id)] = cls(cap=1)


def reset(pane_id: str) -> None:
    """Forget the mirrored line (the screen proved the composer empty)."""
    with _lock:
        _lines.pop(str(pane_id), None)
