"""Extract Claude Code TOOL CALLS from the terminal screen render (independent — no JSONL).

Claude renders tool activity in THREE shapes, all documented from live captures in
``docs/reference/claude_tool_call_rendering.md`` (read it before changing anything here — every
rule below is anchored to a shape observed on a real pane, not to a remembered one):

  * structured header   ``● Write(snake.py)``                  -> tool=Write,  target=snake.py
  * MCP header          ``● mcp__vault__search(q)``            -> tool=mcp__vault__search, target=q
  * MCP spinner/summary ``Calling example-mcp-vault 2 times, running 1 shell command · 3s…``
                        ``Called example-mcp-vault 2 times, ran 1 shell command``
                                                             -> tool=example-mcp-vault (one row)
  * bare / spaced name  ``● CronList`` · ``● Stop Task``       -> tool from the KNOWN-TOOLS list
  * collapsed activity  ``Ran 1 shell command``                -> tool guessed from the verb

The collapsed rows are the reason this file was under-capturing by ~half: they carry NO ``●`` and
NO "(ctrl+o to expand)" suffix, so the old header-only rules never saw them, and every Bash / Read
/ Edit on a run was lost. ``claude_transcript`` already recognises exactly these rows in order to
keep them OUT of chat — correctly, they are not prose — but nothing routed them IN here.

The MCP rows are the same class (run 2026-07-24_0007: the pane displayed ``Calling
example-mcp-vault …`` through a whole tool sweep and the store held ZERO rows for it). The
spinner's elapsed meter TICKS (``· 3s…`` -> ``· 20s…``) and the verb inflects when the batch
settles (``Calling``/``running`` -> ``Called``/``ran``), so the target is canonicalised — meter
and ellipsis stripped, counting clauses reduced to their ``<count> <noun>`` core — making every
frame of one batch the SAME (tool, target): the within-screen fold then collapses running and
settled renders to one row, exactly the running->settled discipline. The name must carry the
identifier proof (a hyphen or the ``mcp__`` prefix — ``claude_transcript``'s anti-overreach
discipline verbatim): "Calling the shots 2 times" and "Called 911 2 times" are prose.

ANTI-OVER-REACH (this module's standing hazard): ``●`` is Claude's ASSISTANT BULLET, not a tool
marker. ``● main`` (a git-branch row) and ``● CronList`` are textually identical in shape, and
ordinary prose sits on ``●`` too. So a name carrying no parentheses is accepted ONLY when it is in
``KNOWN_TOOLS``. There is deliberately no general bare-word pattern.

Best-effort by nature (the terminal shows summaries, not structured args); the durable record is
what the CLI printed.
"""
from __future__ import annotations

import re
from typing import List

# ── The KNOWN-TOOLS list ──────────────────────────────────────────────────────
# Gate for the shapes that carry no parentheses to prove themselves with. Names are matched
# case-sensitively and may contain a space ("Web Search", "Stop Task", "Task Output") — the CLI
# renders several tools with their display name, not their internal one.
#
# WHY AN ALLOWLIST AND NOT A PATTERN — measured, not assumed. Mining every `● <Name>` header across
# 2381 real captures (the live PTY ring, the chat archives and this repo's fixtures) yields only
# ELEVEN distinct names, and one of them is:
#
#     19x  'NowWebSearchandWebFetch'      <- "Now WebSearch and WebFetch…" with the spaces dropped
#
# A mid-repaint capture fuses prose into something shaped exactly like a CamelCase tool name. Any
# rule that accepts a bare capitalised word would file that as a tool call and, worse, strip it out
# of chat as chrome. The list is the only thing standing between the parser and that whole class.
#
# TO ADD A NAME: confirm it appears as a real header in a capture (the mining above is the method),
# never because it merely exists in some tool surface. `Explore` was added on 43 live occurrences.
# `NowWebSearchandWebFetch` is deliberately NOT here despite 19, and a test pins it out.
KNOWN_TOOLS = frozenset({
    # file + shell
    "Bash", "Read", "Write", "Edit", "MultiEdit", "Glob", "Grep", "LS", "Update",
    "NotebookRead", "NotebookEdit", "Edit Notebook", "Read Notebook",
    # web / skills / artifacts
    "WebFetch", "WebSearch", "Web Search", "Web Fetch", "Fetch", "Skill", "Artifact",
    # agents + messaging ("Explore" is the read-only search subagent — 43 live occurrences)
    "Agent", "Explore", "Task", "SendMessage", "AskUserQuestion",
    # session plumbing
    "ToolSearch", "EndConversation",
    # background tasks (display names carry a space)
    "Task Output", "TaskOutput", "TaskCreate", "TaskUpdate", "TaskGet", "TaskList",
    "TaskStop", "Stop Task", "Monitor",
    # scheduling
    "CronCreate", "CronList", "CronDelete", "ScheduleWakeup",
    # session/mode control
    "EnterPlanMode", "ExitPlanMode", "EnterWorktree", "ExitWorktree",
    "DesignSync", "PushNotification", "RemoteTrigger", "Workflow", "ReportFindings",
    "TodoRead", "TodoWrite", "SendUserFile",
})

# `● Name(args)` — args may be followed by trailing text (`● Task Output(non-blocking) bn0npsa8v`),
# so the closing paren is NOT anchored to end-of-line. The name may contain ONE internal space —
# or be an MCP tool id (`mcp__<server>__<tool>`, the codex card's arming mirrored: the `mcp__`
# prefix is its own proof, no KNOWN_TOOLS membership needed).
_TOOL_PAREN_RE = re.compile(r"^●\s*([A-Z][A-Za-z]*(?:\s[A-Z][A-Za-z]*)?|mcp__[\w-]+)\((.*?)\)\s*(.*)$")
# `● Name` with no parentheses at all — gated on KNOWN_TOOLS, never a general word (see module doc).
_TOOL_BARE_RE = re.compile(r"^●\s*([A-Z][A-Za-z]*(?:\s[A-Z][A-Za-z]*)?)\s*$")
# The legacy collapsed form, kept: older builds suffixed the summary this way.
_TOOL_SUMMARY_RE = re.compile(r"^●\s*(.+?)\s*\(ctrl\+o to expand\)\s*$", re.IGNORECASE)
# `⎿` result/continuation. NOTE the char after it may be a NBSP (U+00A0) — `\s` matches it, but do
# not narrow this to a literal space (see the reference doc).
_RESULT_RE = re.compile(r"^\s*⎿\s+(.*)$")

# ── MCP call rows (spinner + settled summary) ─────────────────────────────────
# `Calling example-mcp-vault 2 times, running 1 shell command · 3s…` (in flight, ticking),
# `Calling example-mcp-vault · 11s…` (single call), `Called example-mcp-vault 2 times, ran 1
# shell command` (settled summary). The name is one bare token between the verb and the count /
# meter; the elapsed meter is optional. Canonicalised in `extract_tool_calls` (see the module
# docstring) so every frame of one batch shares one (tool, target).
_MCP_ELAPSED = r"\d+\s*[hms](?:\s*\d+\s*[ms])*"
_MCP_CALL_RE = re.compile(
    r"^●?\s*Call(?:ing|ed)\s+(\S+?)"
    r"(?:\s+(\d[\d,]*)\s+times?\b((?:\s*,\s*\S+\s+\d[\d,]*\s+\S+(?:\s+\S+)?)*))?"
    r"\s*(?:·\s*" + _MCP_ELAPSED + r")?\s*(?:…|\.\.\.)?\s*$", re.IGNORECASE)


def _mcp_row(line: str):
    """{tool, target, status} for an MCP spinner/summary row, else None.

    The name must carry the identifier proof — a hyphen (``example-mcp-vault``) or the
    ``mcp__`` prefix — or the row is prose wearing the shape (``claude_transcript``'s
    ``_MCP_SPINNER_RE`` discipline: "Calling it done…" and "Called 911 2 times" stay out).
    """
    m = _MCP_CALL_RE.match(line)
    if not m:
        return None
    name, count, clauses = m.group(1), m.group(2), m.group(3)
    if "-" not in name and not name.startswith("mcp__"):
        return None
    target = name
    if count:
        target = f"{name} {count} times"
        nouns = []
        for clause in (clauses or "").split(","):
            toks = clause.split()
            if len(toks) >= 2 and toks[0][0].isalpha() and toks[1][0].isdigit():
                nouns.append(" ".join(toks[1:]))         # drop the verb, keep "<count> <noun>"
        if nouns:
            target += ", " + ", ".join(nouns)
    return {"tool": name, "target": target, "status": ""}

# ── Collapsed ACTIVITY rows ───────────────────────────────────────────────────
# "Ran 1 shell command" · "Read 1 file, listed 1 directory" · "Making 1 scratchpad edit +2…" ·
# "Reading 1 file, running 1 shell command…". Optional leading `●` (the CLI is inconsistent about
# it), then `<verb> <count> <noun>` — the COUNT is what makes this a machine-printed summary rather
# than prose, so it is required. Ends optionally with a `+N -M` edit counter, a `· <elapsed>` meter
# and/or an ellipsis.
_ACTIVITY_RE = re.compile(
    r"^●?\s*("
    r"(?:[A-Z][a-z]+)\s+\d[\d,]*\s+[a-z][\w-]*"          # "Ran 1 shell", "Making 1 scratchpad"
    r".*?"
    r")\s*(?:…|\.\.\.)?\s*$"
)
_HAS_COUNT_RE = re.compile(r"\b\d[\d,]*\s+[a-z]")

# verb at the start of a collapsed summary -> a best-guess tool name
_VERB_TOOL = {
    "reading": "Read", "read": "Read", "listing": "LS", "listed": "LS",
    "running": "Bash", "ran": "Bash", "writing": "Write", "wrote": "Write",
    "editing": "Edit", "edited": "Edit", "updated": "Edit", "making": "Edit", "made": "Edit",
    "searching": "Grep", "searched": "Grep", "fetching": "WebFetch", "fetched": "WebFetch",
    "globbing": "Glob", "creating": "Write", "created": "Write",
}

# A status that is still in flight — the CLI overwrites these with a settled one. When the same
# call is seen twice in a screen, the settled status is the one worth recording.
_PROVISIONAL = ("initializing", "fetching", "searching", "running", "loading", "waiting")


def _is_provisional(status: str) -> bool:
    s = (status or "").strip().lower()
    return not s or s.endswith("…") or s.endswith("...") or s.startswith(_PROVISIONAL)


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for EVERY tool call visible in the screen lines, in order.

    Repeats are kept, deliberately. Five ``Ran 1 shell command`` rows are five different commands
    (``ls``, a pygame probe, ``py_compile``, ``pwd``, ``curl`` on the live run) and collapsing them
    by text would hide four real calls behind one — worse than under-capturing, because the record
    then looks complete. What this returns is the visible WINDOW; deciding which of those calls are
    already stored is the store's job, by ORDINAL POSITION (``tool_calls.store.sync_tool_calls``),
    the same rule the user-turn capture uses. Text cannot make that call: a repaint and a genuine
    re-run are identical text, and differ only in where they sit in the sequence.

    One collapse IS applied, and only within a single header's own rows: consecutive captures of
    the SAME call whose status settles (``Skill(api)`` at ``Initializing…`` then at ``Successfully
    loaded skill``) are one call whose result arrived, not two.
    """
    from observatory.claude_transcript import normalize_bullets   # claude's "⏺" → "●"
    lines = normalize_bullets(lines)
    out: list = []
    pending = None

    def _flush():
        nonlocal pending
        if not pending:
            return
        prev = out[-1] if out else None
        same = (prev is not None
                and prev["tool"] == pending["tool"]
                and prev["target"] == pending["target"])
        if same and _is_provisional(prev["status"]) and not _is_provisional(pending["status"]):
            prev["status"] = pending["status"]      # the result landed — same call, not a new one
        elif same and _is_provisional(pending["status"]):
            pass                                    # a repaint of the row we just took
        else:
            out.append(pending)
        pending = None

    for raw in lines or []:
        line = str(raw).rstrip()

        m = _TOOL_PAREN_RE.match(line)
        if m:
            name, args, trailing = m.group(1).strip(), m.group(2).strip(), m.group(3).strip()
            _flush()
            target = f"{args} {trailing}".strip() if trailing else args
            pending = {"tool": name, "target": target, "status": ""}
            continue

        s = _TOOL_SUMMARY_RE.match(line)
        if s:
            _flush()
            desc = s.group(1).strip()
            verb = (desc.split() or [""])[0].lower()
            pending = {"tool": _VERB_TOOL.get(verb, "Tool"), "target": desc, "status": ""}
            continue

        b = _TOOL_BARE_RE.match(line)
        if b and b.group(1).strip() in KNOWN_TOOLS:
            _flush()
            pending = {"tool": b.group(1).strip(), "target": "", "status": ""}
            continue

        a = _ACTIVITY_RE.match(line)
        if a and _HAS_COUNT_RE.search(a.group(1)):
            desc = a.group(1).strip().rstrip("…. ")
            verb = (desc.split() or [""])[0].lower()
            if verb in _VERB_TOOL:                      # a KNOWN activity verb, never a bare word
                _flush()
                pending = {"tool": _VERB_TOOL[verb], "target": desc, "status": ""}
                continue

        mcp = _mcp_row(line)
        if mcp:
            _flush()
            pending = mcp
            continue

        r = _RESULT_RE.match(line)
        if r and pending and not pending["status"]:
            pending["status"] = r.group(1).strip()[:120]
            continue

    _flush()
    return out
