"""Extract Qwen (qwen-code) CLI TOOL CALLS from the terminal screen render (independent — no agent
storage).

qwen-code is a gemini-cli fork but renders tools differently from Antigravity's ``● Tool(args)``:
each call is a status-glyph line ``<glyph>  ToolName args``, the glyph cycling running -> done::

    ⊶  WriteFile Writing to snake_qwen.py
    ✓  WriteFile Writing to snake_qwen.py
    ✓  Edit hi_qwen.txt
    ✓  Shell python3 -m py_compile snake_qwen.py && echo OK [in /home/user/.../sandbox]

We record ``{tool, target, status}`` per call. The GLYPH is the running/settled signal (the same
shape antigravity's ``○``/``●`` carries): ``⊶`` -> ``status=""``, ``✓``/``✔`` -> ``status="done"``,
so ``tool_calls.store``'s settle-replace collapses a call's two renders into ONE row.

That pairing only works if the two frames agree on ``tool`` + ``target``, and qwen's DON'T by
themselves (validation nro 5, run 2026-07-25_0006, live pane 9905c8d73f39 + the operator's
2026-07-24 evidence) — so this module normalises all three ways they diverge:

  * the VERB conjugates between frames — ``Reading x…`` -> ``Read x``, ``Listing /tmp…`` ->
    ``Listed /tmp``, ``Searching 2 patterns…`` -> ``Searched 2 patterns`` — including inside a
    compound summary target (``2 patterns, reading a.py, listing .`` -> ``…, read a.py, listed .``);
  * the running frame ends in an ellipsis ``…``;
  * the trailing metadata differs — running: ``[in <dir>] [timeout: 120000ms]``; settled:
    ``[in <dir>]        (0s · timeout 2m)`` — and the old ``$``-anchored ``[in …]`` rule stripped
    NOTHING when a second token followed it.

The residual the text cannot fix — the two frames CUT the command at different screen columns —
is the store's job (qwen is in ``_SETTLE_SOURCES``; its prefix rule folds a settled row onto its
truncated running row). The ``✦``/``◆`` reply and ``∴ Thought`` header are prose, not tool calls,
and are ignored. Stdlib only, no I/O.
"""
from __future__ import annotations

import re
from typing import List

# Leading status glyph qwen-code paints before a tool name: ⊶ running, ✓/✔ done.
_GLYPH = "[✓✔⊶]"            # ✓ ✔ ⊶
_RUNNING_GLYPH = "⊶"
# <glyph>  ToolName <args>  — two spaces after the glyph, a CamelCase tool name, then the args.
_TOOL_RE = re.compile(r"^\s*(" + _GLYPH + r")\s+([A-Z]\w+)\s+(.+?)\s*$")
# The REJECTED frame. qwen swaps the glyph for an ASCII ``x``, prints the raw ARGS JSON instead of
# the display form, and follows it with the reason (live pane f4fdee4c733e, strip rows 972+980):
#     ⊶  WriteFile Writing to tiny_worm.py
#     x  WriteFile {"file_path":"/home/…/sandbox/tiny_worm.py","content":"#!/usr/bin/env
#        File /home/…/tiny_worm.py has not been read in this session. Use the read_file tool first…
# Without it the call's running row NEVER settles (that pane's row 3 stayed status-"" for good) and
# the failure is not recorded at all. ``x`` is also an ordinary word, so — the ``?``/AskUserQuestion
# lesson — the rule demands qwen's exact glyph column (indent + two spaces) AND a JSON args blob
# behind it. A rejected frame rendered in the DISPLAY form would be missed, not mis-parsed.
_FAIL_RE = re.compile(r"^\s{2,}x\s{2}([A-Z]\w+)\s+(\{\".+?)\s*$")
#: The args keys that name the file a rejected call was about; reduced to the last path segment
#: because the ARGS carry the ABSOLUTE path while the running frame shows what qwen DISPLAYED
#: (the workspace-relative name) — matching forms is what lets the store settle the pair. A nested
#: display path (``src/app.py``) simply will not match, leaving two rows: a miss, never a wrong merge.
_ARGS_PATH_RE = re.compile(r'"(?:file_path|absolute_path|path|filename)"\s*:\s*"([^"]+)"')
_ARGS_CMD_RE = re.compile(r'"(?:command|cmd)"\s*:\s*"((?:[^"\\]|\\.)*)"')
#: A JSON args blob that names neither is kept, bounded — never the whole 4 kB content field.
_ARGS_KEEP = 160
# Trailing metadata qwen appends AFTER the real target — never part of the command/path. Stripped
# REPEATEDLY (a running Shell frame carries "[in <dir>] [timeout: 120000ms]", a settled one
# "[in <dir>]   (0s · timeout 2m)"), each alternative optionally truncated at the capture width:
#   * the cwd hint "[in /some/dir]" (the closing "]" is optional — a wrapped strip row can cut it)
#   * the request timeout "[timeout: 120000ms]"
#   * the settled timing suffix "(0s · timeout 2m)" / "(1.4s · timeout 2m"
#   * the running frame's own "…" ellipsis
_TRAILING_RES = (
    re.compile(r"\s*\[in [^\]]*\]?\s*$"),
    re.compile(r"\s*\[timeout:[^\]]*\]?\s*$"),
    re.compile(r"\s*\(\d+(?:\.\d+)?s\s*·[^)]*\)?\s*$"),
    re.compile(r"\s*…\s*$"),
    # The pane's right edge — the box border / block cursor qwen paints in the last column of
    # every padded row. Without it one tool call arrives as three distinct targets (bare, `… │`,
    # `… █`) and the store files all three (cli_corpus/qwen: 18 rows for 6 real calls).
    re.compile(r"(?:\s*[█░▒▓]|\s{2,}[│┃])\s*$"),
)
#: running PRESENT-PARTICIPLE tool name -> the settled frame's verb. Only the known running/settled
#: PAIRS: never a mapping that could merge two genuinely different tools.
_TOOL_VERB_MAP = {
    "Reading": "Read",
    "Listing": "Listed",
    "Searching": "Searched",
    "Writing": "WriteFile",
}
#: The same conjugation INSIDE a compound summary target ("2 patterns, reading a.py, listing ."),
#: applied only to the LEADING BARE word of a comma-separated clause of a summary-shaped tool
#: (below) — so a quoted glob ("'reading' in ."), a filename (reading_list.md) and any Shell
#: command text are untouched.
_CLAUSE_VERB_MAP = {"reading": "read", "listing": "listed", "searching": "searched"}
#: Tools whose target IS qwen's own generated summary (the only place the clause map may run).
_SUMMARY_TOOLS = {"Read", "Listed", "Searched"}


def _strip_trailing(target: str) -> str:
    """Peel every trailing qwen metadata token, repeatedly, until none remain."""
    prev = None
    while prev != target:
        prev = target
        for rx in _TRAILING_RES:
            target = rx.sub("", target)
        target = target.rstrip()
    return target


def _canonical_clauses(target: str) -> str:
    """Map the leading bare verb of each ``, ``-separated clause to its settled tense."""
    out = []
    for clause in target.split(", "):
        head, sep, rest = clause.partition(" ")
        mapped = _CLAUSE_VERB_MAP.get(head)
        out.append(f"{mapped}{sep}{rest}" if mapped else clause)
    return ", ".join(out)


def _args_target(args: str) -> str:
    """The rejected frame's ARGS JSON, reduced to the same target its running frame displayed."""
    m = _ARGS_PATH_RE.search(args)
    if m:
        return m.group(1).replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    m = _ARGS_CMD_RE.search(args)
    if m:
        return m.group(1)[:_ARGS_KEEP]
    return args[:_ARGS_KEEP]


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each ``<glyph> ToolName args`` call visible, in order.

    ``status`` is ``""`` while the row renders running (``⊶``), ``"done"`` once it settles
    (``✓``/``✔``) and ``"error"`` when qwen REJECTED the call (``x``) — the store pairs the
    renders of one invocation on that signal.
    """
    out: list = []
    for raw in lines or []:
        row = str(raw).rstrip()
        fail = _FAIL_RE.match(row)
        if fail:
            out.append({"tool": fail.group(1), "target": _args_target(fail.group(2)),
                        "status": "error"})
            continue
        m = _TOOL_RE.match(row)
        if not m:
            continue
        glyph, tool, target = m.group(1), m.group(2), m.group(3).strip()
        target = _strip_trailing(target)
        if tool == "WriteFile" and target.startswith("Writing to "):
            target = target[len("Writing to "):].strip()
        tool = _TOOL_VERB_MAP.get(tool, tool)
        if tool in _SUMMARY_TOOLS:
            target = _canonical_clauses(target)
        out.append({"tool": tool, "target": target,
                    "status": "" if glyph == _RUNNING_GLYPH else "done"})
    return out
