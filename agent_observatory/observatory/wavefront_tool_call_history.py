"""Extract Wavefront (Holo Army local-LLM soldier) TOOL CALLS from the terminal screen render (independent — no db).

Wavefront is the Holo Army "soldier" — a local LLM (e.g. gemma-4-12B-it) running with native tool
use. On screen it prints each tool call on ONE line, prefixed with a black-right-pointing small
triangle (U+25B8) and (optionally) followed by a status glyph::

    ▸ <tool_name> <arg>  ✓           ← success (U+2713)
    ▸ <tool_name> <arg>  ✗           ← failure (U+2717)
    ▸ <tool_name> <arg>              ← (no status glyph)

Raw tool name -> canonical tool name:

  write_file, create_file       -> Write
  read_file                     -> Read
  edit_file, patch_file         -> Edit
  bash, run_shell               -> Bash

Lines that LOOK like tools but are NOT emitted:

  ▸ finish <msg>  ✓              — Wavefront's turn-completion marker (paired with "✓ done").
                                   It is NOT a tool call — it is the local soldier's way of saying
                                   "I'm done with this turn." We must not double-count it.
  ▸ auto                        — Wavefront's auto-approve line, NOT a tool.
  ✓ done  <msg>                 — Turn-completion summary line, NOT a tool.
  ◆ <model> › <user text>       — Prompt / user-input line (chrome).
  ᛝ◢◣ᛝ HOLO ARMY                — Banner (chrome).
  gemma-… · tools: native · …   — Banner (chrome).
  Ready — type what you want …  — Banner (chrome).

Best-effort by nature (the terminal shows summaries, not structured args); the durable record is
what the CLI printed.
"""
from __future__ import annotations

import re
from typing import List

# Tool line: ▸ <raw_tool_name> <rest...>
# (▸ is U+25B8 BLACK RIGHT-POINTING SMALL TRIANGLE)
_TOOL_LINE_RE = re.compile(r"^\s*▸\s+(\S+)\s+(.*?)\s*$")

# Raw tool name -> canonical tool name (UNKNOWN names are kept as-is, capitalised).
_TOOL_NAME_MAP = {
    "write_file": "Write",
    "create_file": "Write",
    "read_file": "Read",
    "edit_file": "Edit",
    "patch_file": "Edit",
    "bash": "Bash",
    "run_shell": "Bash",
}

# Tool names that LOOK like tools on screen but are NOT tool calls — they are turn-end /
# auto-approve chrome that wavefront prefixes with the same `▸` glyph.
_NOT_A_TOOL = frozenset({"finish", "auto"})

# Trailing status glyph (✓ = ok, ✗ = error) and any whitespace before it — and, since the
# 2026-10-27 restyle, the call's duration after it ("▸ edit_file app.py  ✓  0.1s"). A zero-arg
# call ("  ▸ ls  ✓  0.0s") leaves the glyph at the very start of the rest, with no space before it.
_STATUS_TAIL_RE = re.compile(r"(?:^|\s+)(✓|✗)(?:\s+\d+(?:\.\d+)?s)?\s*$")


def _canonical(raw_name: str) -> str:
    """Map a raw wavefront tool name to its canonical name; unknown names kept (capitalised)."""
    if raw_name in _TOOL_NAME_MAP:
        return _TOOL_NAME_MAP[raw_name]
    # Unknown tool name: keep it as-is, capitalised is fine.
    return raw_name.capitalize() if raw_name and raw_name[0].islower() else raw_name


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each tool call visible in the screen lines, in order.

    ``status`` is ``"ok"`` for a trailing ✓, ``"error"`` for a trailing ✗, and ``""`` when the
    line carries no status glyph. ``finish`` / ``auto`` lines are NEVER emitted.
    """
    out: list = []
    for raw in lines or []:
        line = str(raw).rstrip()
        m = _TOOL_LINE_RE.match(line)
        if not m:
            continue
        raw_name = m.group(1)
        if raw_name in _NOT_A_TOOL:
            continue
        rest = m.group(2)
        status = ""
        ms = _STATUS_TAIL_RE.search(rest)
        if ms:
            status = "ok" if ms.group(1) == "✓" else "error"
            rest = rest[: ms.start()].rstrip()
        out.append({"tool": _canonical(raw_name), "target": rest, "status": status})
    return out