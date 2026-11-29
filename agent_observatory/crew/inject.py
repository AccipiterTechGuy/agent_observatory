"""inject.py — decide AI-vs-shell payload + chunk text for safe PTY delivery.

A typed line goes to an AI agent's prompt (claude/codex) — the agent must run shell
commands via its own tool; a shell pane (bash/python) runs the line directly. The bootstrap
and turn prompts themselves come from roles.py; this module only classifies the pane and
chunks long text so a single PTY write never triggers Ink "Pasted Content" grouping.
"""
from __future__ import annotations

from typing import Optional

from observatory import pty_chunk

_AI_KINDS = {"claude", "codex", "opencode", "qwen", "antigravity", "hermes", "grok"}
_AI_ARGV0 = {"claude", "codex", "opencode", "qwen", "agy", "node", "hermes", "grok"}  # codex runs as node


def is_ai_pane(agent_kind: Optional[str], argv: Optional[list]) -> bool:
    """True for an interactive AI agent pane (claude/codex), False for a shell pane."""
    if agent_kind and str(agent_kind).strip().lower() in _AI_KINDS:
        return True
    if argv:
        import os
        base = os.path.basename(str(argv[0])).lower()
        return base in _AI_ARGV0
    return False


def chunk(text: str, budget: int = 400) -> list:
    """Split `text` into <=budget-char pieces on a single line (newlines stripped).

    Facade over :func:`observatory.pty_chunk.chunk_line` (B4: the crew and the train shared
    two byte-identical copies of this recipe). The 400 default is the CREW's budget and stays
    here — the shared helper deliberately has none."""
    return pty_chunk.chunk_line(text, budget)
