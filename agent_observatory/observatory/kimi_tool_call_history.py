"""Extract Kimi Code CLI TOOL CALLS from the rendered terminal screen (independent — no JSONL/db).

Kimi (launched --auto, kimi's Never Ask mode) renders tool activity in these shapes (0.28.1; older builds used ``•``
where current builds use ``●`` — both are accepted):

    ⠴ Using WriteFile                                  (braille spinner, no args — skipped)
    •/● Used WriteFile (snake.py)                      (completed -> tool=WriteFile, target=snake.py)
    •/● Used Read (agent_observatory/x.py) · 206 lines (the "· <result>" suffix -> status)
    •/● Used Edit (x.py) · +10 -4                      (edit counter -> status)
    •/● Used Grep (kimi) · 19 matches                  (match count -> status)
    •/● Used ReadMediaFile (x.png) · image (image/png, 75 B)   (status may itself carry PARENS)
    •/● Used TaskList                                  (BARE form — whitelist only, see below)
    •/● Using TaskOutput (bash-a91hdjex)               (in-progress form of the same call)
    ● Using TodoList (Test read-only tools)            (args-carrying RUNNING frame of a bare-whitelist
                                                        tool — DROPPED: it settles to the bare row and
                                                        would never fold, one phantom row per call)
    •/● Ran a command                                  (shell call — the tool header)
      $ python3 -m py_compile worm_game.py             (the command -> tool=Bash, target)
      OK                                               (trailing output -> status)
      Command executed successfully.                   (settled result -> status, when printed)
    ● bash task started in background (long sleep)     (background lifecycle -> tool=Bash, started)
    ✗ bash task stopped (long sleep · stopped — done)  (background lifecycle -> tool=Bash, stopped)
    ⏺/● Explore Agent Running|Completed (desc) · 3 tools · 48s · 11.4k tok   (sub-agent run)
    ⠼ Explore Agent Running (desc) · 3 tools · 45s …   (braille in-progress — folds into settled)
    ─ Agent Swarm ─ <title> ─                          (AgentSwarm panel -> tool=AgentSwarm)

ANTI-OVER-REACH (this module's standing hazard): ``●`` is ALSO Kimi's thinking/reply bullet, so a
line is only ever a tool call when it carries the ``Used``/``Using`` verb with a parenthesised
arg list, the exact ``Ran a command`` / ``Running a command`` header, a ``bash task
started/stopped`` lifecycle row, an ``<Kind> Agent Running|Completed`` row, or the AgentSwarm
panel header. Bare-name matching (no parens) is allowed ONLY for a whitelist of tools kimi
renders without an arg list (observed: ``TaskList``, ``TodoList``, ``CronList``) — ``● Read``
alone could be prose.

Kimi REPRINTS the whole conversation on every repaint, so a full-ring capture holds each call once
PER REPAINT. The capture is trimmed to the last repaint (kimi_transcript.trim_to_last_repaint)
before extraction, and exact repeats collapse — re-feeding the same capture is idempotent. The
ptyd ``strip`` render also CONCATENATES CR-overwritten row redraws into mega-lines, so the same
``_segment`` pre-pass the chat parser uses runs here first (shapes doc §0); rows inside those
mega-lines (a braille agent-run spinner glued to a status bar) become parseable again. The writer
(tool_calls.store.sync_tool_calls) hash-dedups across sweeps. Pure, no I/O — part of the
read-only observatory/ package (the app.py startup AST self-check scans it): pure imports only.
"""
from __future__ import annotations

import re
from typing import List

from . import kimi_transcript

# "•/● Used WriteFile (snake.py)" · "•/● Used Grep (kimi) · 19 matches" — bullet, verb, Tool name,
# (args), optional "· <result>" suffix. TWO forms, status form tried FIRST: the status may itself
# contain PARENS ("· image (image/png, 75 B)"), and a single greedy "(.*)\)" would swallow the
# status into the args. Anchoring the split on the FIRST ")" followed by " · " keeps both sides
# clean; args containing ")" still work because only a paren followed by " · " can end them.
# The bare "⠴ Using WriteFile" braille spinner (no parenthesised args) is intentionally NOT matched.
_KIMI_TOOL_STATUS_RE = re.compile(
    r"^\s*[•●]\s+(Used|Using)\s+([A-Za-z]\w*)\s*\((.*?)\)\s+·\s+(.*\S)\s*$", re.IGNORECASE)
_KIMI_TOOL_RE = re.compile(
    r"^\s*[•●]\s+(Used|Using)\s+([A-Za-z]\w*)\s*\((.*)\)\s*$", re.IGNORECASE)
# Bare-name tools kimi renders WITHOUT a parens arg list — whitelist ONLY (anti-over-reach).
_KIMI_BARE_TOOL_RE = re.compile(
    r"^\s*[•●]\s+(Used|Using)\s+(TaskList|TodoList|CronList)\s*$", re.IGNORECASE)
_KIMI_BARE_TOOL_NAMES = frozenset({"tasklist", "todolist", "cronlist"})
# Shell calls render as their own header + the command on the next "$ …" line (blank lines may
# sit between them in the strip render). "Running a command" is the in-progress form.
_KIMI_RAN_RE = re.compile(r"^\s*[•●]?\s*Ran a command\s*$", re.IGNORECASE)
_KIMI_RUNNING_RE = re.compile(r"^\s*[•●]?\s*Running a command\b", re.IGNORECASE)
_KIMI_CMD_RE = re.compile(r"^\s*\$\s+(.*\S)\s*$")
_KIMI_CMD_OK_RE = re.compile(r"^\s*Command executed successfully\.", re.IGNORECASE)
# Background Bash lifecycle (shapes doc §3). The stopped row's parens carry
# "<desc> · stopped — <reason>"; the target is the description it shares with the started row.
_KIMI_BG_START_RE = re.compile(r"^\s*[•●]\s+bash task started in background\s*\((.*)\)\s*$", re.IGNORECASE)
_KIMI_BG_STOP_RE = re.compile(r"^\s*[•●✗]\s+bash task stopped\s*\((.*)\)\s*$", re.IGNORECASE)
# Sub-agent runs (shapes doc §5): "⏺/● <Kind> Agent Running|Completed (<desc>) · N tools · Ns ·
# N.Nk tok" (settled) and the braille-spinner in-progress render (folds into the settled row).
_KIMI_AGENT_RUN_RE = re.compile(
    r"^\s*[•●⏺]\s+\w+\s+Agent\s+(Running|Completed)\s*\((.*)\)\s*(?:·\s*(.*\S))?\s*$", re.IGNORECASE)
_KIMI_AGENT_SPINNER_RE = re.compile(
    r"^\s*[⠀-⣿]\s+\w+\s+Agent\s+Running\s*\((.*)\)\s*(?:·\s*(.*\S))?\s*$", re.IGNORECASE)
# The AgentSwarm panel: "─ Agent Swarm ─ <title> ───" header; its "✓ Completed." footer settles it.
_KIMI_SWARM_HEAD_RE = re.compile(r"^\s*[─—-]+\s*Agent Swarm\s*[─—-]+\s*(.*?)\s*[─—-]*$", re.IGNORECASE)
_KIMI_SWARM_DONE_RE = re.compile(r"^\s*✓\s*Completed\.", re.IGNORECASE)
# Any line that OPENS a new screen region — ends a shell call's trailing-output collection.
_KIMI_REGION_RE = re.compile(r"^\s*[•●✦✨✗⏺⠀-⣿╭]")


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each tool call visible in the screen lines, in order.

    Distinct invocations are kept distinct — four ``Used Edit`` calls on the SAME file are four
    entries (their "· +N -M" statuses differ, and even identical ones are separate runs). Only TWO
    collapses apply: the "Using"/"Running"/braille in-progress render of a call folds into its
    settled "Used"/"Ran"/``Completed`` render (one call whose result arrived, not two), and EXACT
    same-signature repeats (repaint cycles that survive the trim, or a re-fed capture) drop — the
    store hash-dedups those across sweeps anyway.
    """
    lines = kimi_transcript.trim_to_last_repaint(lines)
    # Split CR-overwritten row redraws into individual painted rows FIRST (\r is the strip render's
    # same-row redraw separator), then split marker-glued mega-rows into visual segments — the
    # same pre-pass the chat parser runs (shapes doc §0). Without it, a ``● Used TaskList`` row
    # hiding behind spinner/status-bar redraws on one mega-line is invisible to the rules below.
    rows = [chunk for raw in (lines or []) for chunk in str(raw).replace("\x08", "").split("\r")]
    rows = kimi_transcript._segment(rows)
    out: list = []
    flags: list = []              # parallel to out: True while the entry is an in-progress render
    seen: set = set()
    pending_shell = None          # True after "Ran a command", False after "Running", "out" while
    shell_out: list = []          #   collecting trailing output lines for the last Bash entry

    def _emit(tool: str, target: str, status: str, provisional: bool) -> None:
        key = (tool, target)
        if out and flags[-1] and (out[-1]["tool"], out[-1]["target"]) == key:
            if provisional:
                return                           # a repaint of the in-progress row we just took
            out[-1]["status"] = status or out[-1]["status"]   # the result landed — same call
            flags[-1] = False
            seen.add((tool, target, out[-1]["status"]))
            return
        sig = (tool, target, status)
        if sig in seen:
            return                               # exact repeat — repaint residue, not a new call
        seen.add(sig)
        out.append({"tool": tool, "target": target, "status": status})
        flags.append(provisional)

    def _close_shell() -> None:
        """Settle a pending shell call: the explicit result line wins; otherwise the trailing
        output lines collected up to the region end become the status (they are never calls)."""
        nonlocal pending_shell, shell_out
        if pending_shell == "out" and shell_out and out and out[-1]["tool"] == "Bash" \
                and not out[-1]["status"]:
            out[-1]["status"] = "\n".join(shell_out).strip()
            seen.add(("Bash", out[-1]["target"], out[-1]["status"]))
        pending_shell = None
        shell_out = []

    for raw in rows:
        line = str(raw).rstrip()

        m = _KIMI_TOOL_STATUS_RE.match(line) or _KIMI_TOOL_RE.match(line)
        if m:
            _close_shell()
            verb, tool, target = m.group(1), m.group(2).strip(), m.group(3).strip()
            if verb.lower() == "using" and tool.lower() in _KIMI_BARE_TOOL_NAMES:
                # The bare-whitelist tools (TaskList/TodoList/CronList — instant, never
                # long-running) paint an args-carrying RUNNING frame ("● Using TodoList
                # (Test read-only tools)") that SETTLES to the bare row ("● Used TodoList").
                # Kept, it never folds (the targets differ) and never settles in the store —
                # a phantom second row for one invocation (live 2026-07-25). Drop the frame;
                # the settled `Used … (args)` form (if kimi ever paints one) is kept below.
                continue
            suffix = m.group(4) if m.re is _KIMI_TOOL_STATUS_RE else None
            _emit(tool, target, (suffix or "").strip(), provisional=(verb.lower() == "using"))
            continue

        b = _KIMI_BARE_TOOL_RE.match(line)
        if b:
            _close_shell()
            _emit(b.group(2), "", "", provisional=(b.group(1).lower() == "using"))
            continue

        r = _KIMI_RAN_RE.match(line)
        if r or _KIMI_RUNNING_RE.match(line):
            _close_shell()
            pending_shell = bool(r)              # True = settled "Ran", False = in-progress "Running"
            continue

        bg = _KIMI_BG_START_RE.match(line)
        if bg:
            _close_shell()
            _emit("Bash", bg.group(1).strip(), "started", provisional=False)
            continue

        bg = _KIMI_BG_STOP_RE.match(line)
        if bg:
            _close_shell()
            desc = re.split(r"\s*·\s*stopped\b", bg.group(1).strip(), maxsplit=1)[0]
            _emit("Bash", desc, "stopped", provisional=False)
            continue

        ar = _KIMI_AGENT_RUN_RE.match(line) or _KIMI_AGENT_SPINNER_RE.match(line)
        if ar:
            _close_shell()
            if ar.re is _KIMI_AGENT_SPINNER_RE:
                target, suffix, provisional = ar.group(1), ar.group(2), True
            else:
                target, suffix = ar.group(2), ar.group(3)
                provisional = (ar.group(1).lower() == "running")
            _emit("Agent", target.strip(), (suffix or "").strip(), provisional=provisional)
            continue

        sw = _KIMI_SWARM_HEAD_RE.match(line)
        if sw:
            _close_shell()
            _emit("AgentSwarm", sw.group(1).strip(), "", provisional=True)
            continue

        if _KIMI_SWARM_DONE_RE.match(line) and out and flags[-1] and out[-1]["tool"] == "AgentSwarm":
            out[-1]["status"] = "Completed."
            flags[-1] = False
            seen.add(("AgentSwarm", out[-1]["target"], out[-1]["status"]))
            continue

        if pending_shell is not None:
            if not line.strip():
                continue                         # blank spacer between the header and the $ line
            if pending_shell != "out":
                c = _KIMI_CMD_RE.match(line)
                if c:
                    _emit("Bash", c.group(1).strip(), "", provisional=(pending_shell is False))
                    pending_shell = "out"        # following lines may be output / the settled result
                    shell_out = []
                    continue
            else:
                if _KIMI_CMD_OK_RE.match(line) and out and out[-1]["tool"] == "Bash" \
                        and not out[-1]["status"]:
                    out[-1]["status"] = "Command executed successfully."
                    seen.add(("Bash", out[-1]["target"], out[-1]["status"]))
                    pending_shell = None
                    shell_out = []
                    continue
                if _KIMI_REGION_RE.match(line):
                    _close_shell()
                    # fall through: a region line after the output belongs to the NEXT block
                elif kimi_transcript._KIMI_ELISION_RE.match(line):
                    continue                         # the "... (N more lines, ctrl+o …)" row is chrome
                elif kimi_transcript._is_chrome(line.strip(), line):
                    continue                         # a repainted spinner tip / status-bar row glued
                    # between output rows — skipped, output keeps collecting (moon glyphs are not
                    # in _KIMI_REGION_RE — observed live: a "🌗 · Tip: …" row in a Bash status).
                else:
                    shell_out.append(line.strip())   # trailing output -> status, never a call
                    continue
            if pending_shell is not None:
                pending_shell = None
                shell_out = []
                # fall through: a non-$ line right after the header ends the shell call

    _close_shell()
    # Final fold pass: a call whose in-progress/early render survived NON-ADJACENT to its settled
    # row (the "_emit" fold only merges neighbours, and kimi's in-place row re-render lands the
    # settled copy at the END of the kept region — observed live: "Using Write (worm.py)" early,
    # "Used Write (worm.py) · 67 lines" last, 2026-07-22). Merge the later status INTO the FIRST
    # entry with the same (tool, target), so the call keeps its chronological position. An entry
    # that already settled with a status is never merged into — two genuinely distinct calls with
    # the same signature stay distinct.
    merged: list = []
    mflags: list = []
    for entry, flag in zip(out, flags):
        for k, kept in enumerate(merged):
            if (kept["tool"], kept["target"]) == (entry["tool"], entry["target"]) \
                    and (mflags[k] or not kept["status"]):
                kept["status"] = entry["status"] or kept["status"]
                mflags[k] = mflags[k] and flag
                break
        else:
            merged.append(entry)
            mflags.append(flag)
    return merged
