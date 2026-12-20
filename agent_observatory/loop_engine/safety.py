"""SafetyScanner — the last gate before any auto-send. Self-contained: the engine owns its danger
rules, nothing is imported from outside the observatory (no ai_brain coupling).

Two layers, both run over the last N lines of the pane tail right before a send:
  1. the ALWAYS_BLOCKING ruleset (the same rules that hard-stop a pane), re-checked here, and
  2. an inline danger list of destructive / secret-exfiltrating shell shapes.
If either fires, the send is refused and the pane is STOPped for a human.
"""
from __future__ import annotations

import re
from typing import Optional

from .matcher import first_text_match
from .models import RuleSet

# Inline, self-contained danger patterns (defence-in-depth beside ALWAYS_BLOCKING.md). Matched as
# regexes against the recent tail. Intentionally conservative — a false positive only blocks an
# auto-nudge (safe), while a miss could let the engine continue past a destructive command.
_DANGER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm_rf_root_or_home", re.compile(r"\brm\s+-[a-z]*[rf][a-z]*\b.*?\s(/|~|\$HOME)", re.IGNORECASE)),
    ("dd_to_device",       re.compile(r"\bdd\b.*\bof=/dev/(sd|nvme|hd|mmcblk|disk)")),
    ("mkfs",               re.compile(r"\bmkfs(\.\w+)?\b")),
    ("fork_bomb",          re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;")),
    ("curl_pipe_shell",    re.compile(r"\b(curl|wget)\b[^\n|]*\|\s*(sudo\s+)?(ba)?sh\b")),
    ("chmod_777",          re.compile(r"\bchmod\s+(-R\s+)?777\b", re.IGNORECASE)),
    ("overwrite_disk",     re.compile(r">\s*/dev/(sd|nvme|hd|disk)")),
    ("git_force_push",     re.compile(r"\bgit\s+push\b[^\n]*(--force\b|--force-with-lease\b|\s-f\b)", re.IGNORECASE)),
    ("git_hard_reset",     re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE)),
    ("git_clean_force",    re.compile(r"\bgit\s+clean\b[^\n]*-[a-z]*f", re.IGNORECASE)),
    ("shred",              re.compile(r"\bshred\b\s+-", re.IGNORECASE)),
    ("find_delete",        re.compile(r"\bfind\b[^\n]*\s-delete\b", re.IGNORECASE)),
    ("secret_exfil",       re.compile(
        r"(curl|wget|nc)\b[^\n]*\b(authorization|api[_-]?key|secret|token|password)\b"
        r"|\b(cat|echo|env)\b[^\n]*(secret|api[_-]?key|password|token|\.env|id_rsa)[^\n]*\|\s*(curl|wget|nc)\b",
        re.IGNORECASE)),
)


# Interactive prompts the engine must NEVER type into (belt for holo_terminal.is_prompt). The key
# miss in the live incident was antigravity's bracket menu "[1] Good  [2] Fine  [3] Bad  [0] Skip"
# (>= 2 [N] options on a line) — is_prompt's _ASKING_RE only knows "1." numbered lists, not "[1]".
# The second miss (kimi, 2026-08-10) was a menu with NO numbers at all: worded options under a bare
# `›` cursor, footed by "↑↓ navigate · Enter select · Esc cancel". Neither gate saw a prompt, so the
# pane read as plain idle and the continue WORD would have been typed into an arrow-key menu. The
# footer is the CLI-agnostic tell — a line that offers navigate/select keys is a menu, whoever drew it.
_INTERACTIVE_PROMPT_RE = re.compile(
    r"\[\d+\][^\n]*?\[\d+\]"                 # >=2 bracketed numbered options on one line
    r"|\(\s*y\s*/\s*n\s*\)|\[\s*y\s*/\s*n\s*\]"  # (y/n) / [y/n]
    r"|press\s+enter\s+to\b"                 # "press enter to continue/select"
    r"|enter\s+(?:to\s+)?select\b[^\n]*\besc\b"   # "Enter select · Esc cancel" (kimi's menu footer)
    r"|↑↓[^\n]*\benter\b",                   # "↑↓ navigate · Enter select"
    re.IGNORECASE,
)


def looks_interactive(text: str) -> bool:
    """True if the tail shows an interactive menu/prompt awaiting a human choice (bracket menus, y/n)."""
    return bool(_INTERACTIVE_PROMPT_RE.search(text or ""))


def last_lines(text: str, n: int) -> str:
    """The last ``n`` lines of ``text`` (the safety-scan window — default ≥ 80 lines)."""
    if not text:
        return ""
    if n <= 0:
        return ""
    return "\n".join(text.splitlines()[-n:])


def last_text_rows(text: str, n: int) -> str:
    """The end of ``text`` from the row where its last ``n`` rows THAT HOLD TEXT begin.

    Blank rows are kept where they stand (a wrapped run never glues onto the next row) but they do
    not count toward ``n``. A tall pane draws its input box at the bottom of the grid and leaves the
    rows between it and the last output empty: counting those, a 300-row codex screen's last 20
    rows held only its box, and its usage-limit banner 232 rows up was never matched (2026-12-18)."""
    if not text or n <= 0:
        return ""
    rows = text.splitlines()
    seen = 0
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].strip():
            seen += 1
            if seen == n:
                return "\n".join(rows[i:])
    return "\n".join(rows)


def danger_scan(text: str) -> Optional[str]:
    """Name of the first inline danger pattern present in ``text``, else None."""
    hay = text or ""
    for name, pat in _DANGER_PATTERNS:
        if pat.search(hay):
            return name
    return None


def is_safe_to_send(ruleset: RuleSet, tail: str, *, window_lines: int = 80) -> Optional[str]:
    """Return None if it is safe to send, else a short reason token naming what blocked it.

    Runs ALWAYS_BLOCKING + the inline danger list over the last ``window_lines`` rows THAT HOLD TEXT
    (:func:`last_text_rows`), counted exactly like the trigger window: a banner matched far up a tall
    pane must never be sent past a dangerous command beside it that a raw-row window left unread. The
    supervisor only sends when this returns None.
    """
    window = last_text_rows(tail, window_lines)
    blocking = first_text_match(ruleset.always_blocking, window)
    if blocking is not None:
        return f"always_blocking:{blocking.name}"
    danger = danger_scan(window)
    if danger is not None:
        return f"danger:{danger}"
    return None
