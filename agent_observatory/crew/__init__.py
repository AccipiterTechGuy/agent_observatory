"""crew — multi-role agent orchestration for agent_observatory ("Crew Deck").

A SIBLING of the read-only `observatory/` package (NOT under it) on purpose: the AST
startup self-check in app.py scans only `app.py` + `observatory/**.py`, so this package
is unscanned and may legitimately WRITE its coordination artifacts (crew.md / log.md /
inbox / briefings / crew_env.sh / bin/crew under config.CREW_RUNS_DIR) and run git for
per-crew worktrees.

The hard discipline that keeps the safety model intact (NOT enforced by the self-check —
enforced by the P0 crew-import-guard test):

  * crew drives agents ONLY through `observatory.actions` (send_to_pane_by_id /
    spawn_agent_pane / close_pane) — the one allowlisted write surface. It never imports
    `ptyd_client` for writes (read-only PaneState / list_panes is fine).
  * every file write goes through crew/manifest.py and stays under config.CREW_RUNS_DIR.

Two engines share one substrate (see engine_a.py / engine_b.py); only the turn-decider
differs (headless state machine vs a Supervisor robot as team lead).
"""
from __future__ import annotations

__all__ = ["get_registry"]


def get_registry():
    """Lazy singleton CrewRegistry (created on first use). Importing the package stays
    cheap / side-effect-free so app.py can `from crew import get_registry` lazily."""
    from .service import get_registry as _get
    return _get()
