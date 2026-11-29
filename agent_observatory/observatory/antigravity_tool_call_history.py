"""Extract Antigravity (Gemini) CLI TOOL CALLS from the terminal screen render (independent — no
agent storage).

Antigravity renders each tool call as a circled row, RUNNING with a hollow ``○`` and SETTLED with
a filled ``●`` (the glyph change IS the done signal — we record the synthetic status ``"done"``,
which is also what makes the store's cross-sweep settle-replace fire)::

    ○ ListDir(/home/user/agent_observatory_v1/sandbox) (ctrl+o to expand)   running
    ● Create(/home/user/agent_observatory_v1/sandbox/snake.py)              settled
    ● Bash(python3 -m py_compile snake.py) (ctrl+o to expand)
    ● ListPermissions(You have read and write access to the following workspace(s):)
    ● Agent(research: Test Subagent)(This is a test. …)                     sub-agent: double parens
    ● Requested Permission: read file(/home/user/…/sandbox/.env)            consent row

Some settled rows carry the RESULT in the parens instead of the args (``ListPermissions`` above —
its running render was ``○ ListPermissions()``, empty parens). The screen shows a summary, not
structured args, so we record the parens text as ``target`` either way. The trailing
``(ctrl+o to expand)`` / ``(N lines)`` collapse hint is stripped so it never leaks into the
target. The ``▸ Thought …`` reasoning header and prose are NOT tool calls and are ignored.

The status bar repaints OVER tool rows and ptyd's strip joins the redraws into one mega-row
("esc to cancelGemini 3.1 Pro · high● ListPermissions(…)") — the same glued-trio peel the chat
parser runs is applied before matching, or those rows are invisible here.

Per-sweep fold: a running ``○`` row and its settled ``●`` render are ONE invocation — the later
``●`` merges into the first still-running entry with the same tool whose target matches or whose
target is empty (the running render hid the args). Exact repeats (repaint residue) drop; the
writer (tool_calls.store.sync_tool_calls) hash-dedups across sweeps. Stdlib only, no I/O.
"""
from __future__ import annotations

import re
from typing import List

from . import antigravity_transcript

# Trailing collapse hint after the close paren — "(ctrl+o to expand)" or "(N lines)" — never args.
_SUFFIX_RE = re.compile(r"\s*\((?:ctrl\+o[^)]*|\d+\s+lines?)\)\s*$", re.IGNORECASE)
# ○/● ToolName(args) — the circle glyph (hollow = running, filled = settled) + a tool name + parens.
_TOOL_RE = re.compile(r"^([○●])\s+(\w+)\((.*)\)\s*$")
# ○/● Agent(description)(prompt) — a sub-agent run carries TWO paren groups; the description is the
# target (the prompt is the call's input, not its identity).
_AGENT_RE = re.compile(r"^[○●]\s+Agent\((.*?)\)\((.*)\)\s*$")
# ○/● Requested Permission: <what>(<target>) — the consent row; "what(target)" is the target.
_PERMISSION_RE = re.compile(r"^[○●]\s+Requested Permission:\s*(.*\S)\s*$")


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each tool call visible on screen, in order.

    ``status`` is ``""`` while the row renders hollow (○, running) and ``"done"`` once filled
    (●, settled) — antigravity prints no result text on the row itself, so the glyph is all
    there is. Distinct invocations stay distinct; only the running→settled fold and exact
    repeats collapse.
    """
    out: list = []
    seen: set = set()

    def _emit(tool: str, target: str, status: str) -> None:
        if status:
            # The settled render of a call still on screen as RUNNING is the same invocation:
            # fold into the first still-running entry of that tool whose target matches, or
            # whose target is empty (the running render showed no args — ○ ListPermissions()).
            for entry in out:
                if entry["tool"] == tool and not entry["status"] \
                        and (entry["target"] == target or not entry["target"]):
                    entry["target"] = target or entry["target"]
                    entry["status"] = status
                    seen.add((tool, entry["target"], status))
                    return
        sig = (tool, target, status)
        if sig in seen:
            return                                   # exact repeat — repaint residue, not a new call
        seen.add(sig)
        out.append({"tool": tool, "target": target, "status": status})

    for raw in lines or []:
        line = str(raw).rstrip()
        # Peel a status bar glued onto the row by a mid-capture repaint (repeatedly — the strip
        # can hold a chain) so "esc to cancel…● List(…)" still parses as the tool row.
        prev = None
        while prev != line:
            prev = line
            line = antigravity_transcript._GLUED_STATUS_RE.sub("", line).strip()
        line = _SUFFIX_RE.sub("", line)

        m = _AGENT_RE.match(line)
        if m:
            _emit("Agent", m.group(1).strip(), "done" if line.startswith("●") else "")
            continue
        m = _PERMISSION_RE.match(line)
        if m:
            _emit("Permission", m.group(1).strip(), "done" if line.startswith("●") else "")
            continue
        m = _TOOL_RE.match(line)
        if m:
            _emit(m.group(2), m.group(3).strip(), "done" if m.group(1) == "●" else "")
            continue
    return out
