"""runtime.state — process-lifetime singletons + frontend asset plumbing.

Moved verbatim out of ``app.py`` (which re-exports these names so its existing
call sites — ``app._board``, ``app.templates``, ``app._asset_v``,
``app._pane_state``, ``app._session_store``, ``app._tasks``, ``app._now`` /
``app._iso_now`` — keep working unchanged) as part of the app.py → api/ + runtime/
split (A3). One purpose-named category: the in-process state the running service
holds for its whole lifetime, plus the ``?v=`` asset-token helper the templates
depend on.

This module is INSIDE the startup self-check's scanned set (``runtime/`` is scanned
by ``runtime.guard._runtime_sources``), so everything here stays strictly
read-only: constructing singletons and reading static-asset mtimes — no filesystem
mutation.

``set_prompt_submitted_hook`` is wired to ``_pane_state`` HERE, right beside the
PaneState it feeds: separating the hook from the PaneState singleton silently stops
prompt-mark recording (A3 scope note).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from fastapi import WebSocket
from fastapi.templating import Jinja2Templates

from observatory import holo_terminal
from observatory import session_store as session_store_mod
from runtime.gamecraft_foundry import gamecraft_foundry_present
from runtime.space_hub import space_hub_present

# The package root (the dir that holds ``app.py``). This file lives at
# ``<pkg_root>/runtime/state.py``, so two parents up is the package root — the same
# value as ``app._PKG_ROOT``.
_PKG_ROOT = Path(__file__).resolve().parent.parent

# Background tasks (poller + mtime safety-net) own their handles here so the
# lifespan handler can cancel them cleanly on shutdown.
_tasks: List[asyncio.Task] = []

# Frontend asset dirs. ``templates`` and ``_asset_v`` below need these; app.py
# re-imports the same objects (facade) for its static mount + head routes so there
# is exactly one definition of each path.
_TEMPLATES_DIR = _PKG_ROOT / "templates"
_STATIC_DIR = _PKG_ROOT / "static"
_HEAD_ANIMATOR_DIR = _PKG_ROOT / "head_animator"

templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
# A callable (rather than a startup-time boolean) keeps the navbar honest when the
# separately packaged folder is dropped in or removed while Observatory is running.
templates.env.globals["space_hub_present"] = space_hub_present
templates.env.globals["gamecraft_foundry_present"] = gamecraft_foundry_present


# ---------------------------------------------------------------------------
# Lifetime singletons — the per-pane tail-hash MUST persist across polls.
# ---------------------------------------------------------------------------
# One PaneState (per-pane tail hash + last-change ts) lives for the whole process
# lifetime, so the IDLE-after-ms heuristic actually accumulates state between polls
# (the Live terminal grid reads it).
_pane_state = holo_terminal.PaneState()
from observatory import actions as _actions_mod
_actions_mod.set_prompt_submitted_hook(_pane_state.mark_prompt_submitted)
# History view feed: agent transcripts (read on demand) + a RAM accumulator for the
# capture fallback. Both persist across polls for the process lifetime.
_session_store = session_store_mod.SessionStore()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _now().isoformat()


def _asset_v() -> str:
    """Cache-bust token = newest mtime of the frontend static assets.

    Appended as ``?v=<token>`` to the app.css/app.js URLs so a browser ALWAYS
    fetches the current build after a redeploy (no stale cached JS → blank page).
    Holo media is included because app.js also appends this token to sprite/video
    URLs.
    Degrades to "0" if the static dir is unreadable.
    """
    newest = 0.0
    try:
        # EVERY top-level static/*.js + *.css — a hand-maintained list went stale the
        # moment a new page's JS shipped (train.js wasn't listed → browsers kept the
        # cached T1 board against the T1.5 server). Glob = new assets are covered the
        # day they land.
        paths = [p for pat in ("*.js", "*.css") for p in _STATIC_DIR.glob(pat)]
        paths += [
                 # the avatar shell: app.js keys the head IFRAME URLs to this token (&v=),
                 # so a shell-only patch must bump it or open browsers keep the cached iframe.
                 # /talk now serves the de-bundled v2 shell (shell_lab/); track it + its controller
                 # so a v2 change busts the cached iframe. (rollback: point back at lumencore_avatar.html)
                 _HEAD_ANIMATOR_DIR / "shell_lab" / "lumencore_avatar_v2.html",
                 _HEAD_ANIMATOR_DIR / "shell_lab" / "avatar_controller.js"]
        # media dirs whose files templates reference with ?v= — an art swap must
        # bust the cached copy just like a JS change (train_art banner, holo media).
        for media_dir in (_STATIC_DIR / "holo", _STATIC_DIR / "train_art"):
            if media_dir.is_dir():
                paths.extend(p for p in media_dir.rglob("*") if p.is_file())
        for p in paths:
            try:
                m = p.stat().st_mtime
                if m > newest:
                    newest = m
            except OSError:
                continue
    except Exception:
        return "0"
    return str(int(newest))


# ---------------------------------------------------------------------------
# Shared board state (single source of truth for the board snapshot).
# ---------------------------------------------------------------------------
class Board:
    """Holds the latest snapshot dict[id -> UnitOfWork] and the WS client set."""

    def __init__(self) -> None:
        self.units: Dict[str, Any] = {}
        self.generated_at: str = _iso_now()
        self.clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    def snapshot_payload(self) -> Dict[str, Any]:
        """The first-paint payload: full board as plain dicts."""
        out = []
        for unit in self.units.values():
            try:
                out.append(unit.to_dict())
            except Exception:  # a malformed unit never sinks the whole payload
                continue
        return {"units": out, "generated_at": self.generated_at}

    async def broadcast(self, message: Dict[str, Any]) -> None:
        """Send one JSON message to every connected client; drop dead sockets."""
        if not self.clients:
            return
        dead: List[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)


_board = Board()
