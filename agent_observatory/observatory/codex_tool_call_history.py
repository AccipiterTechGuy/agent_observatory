"""Extract Codex CLI TOOL CALLS from the terminal screen render (independent — no JSONL).

Codex marks tool activity two ways, both visible on the screen inside an assistant block:
  * bare tool line:  ``  Write(snake.py)``            -> tool=Write, target=snake.py
  * mcp__ form:      ``  mcp__tool_name(args)``        -> tool=mcp__tool_name, target=args

Tool lines are NOT prefixed by ``●``; that glyph begins assistant prose and is never a tool call.
Tool RESULTS render on a ``⎿``/``└`` line — they become the ``status`` of the preceding tool.

codex 0.144x renders a much wider gutter (all live-proven, validation nro 4 run 2026-07-25_0005,
pane c93fb1a82d63 + the operator's proof-run pane d26a5f269986):
  * ``• Ran <cmd>`` + ``└ <output>``                       -> Bash
  * ``• Added|Edited|Deleted <file> (+N -M)``              -> Write / Edit / Delete
  * ``• Edited 2 files (+0 -6)`` + per-file ``└ <path> (+a -b)`` sub-rows
      -> ONE row PER FILE (the header carries no file; recording it as target '2' and losing
         the second file was the proof-run's multi-file corruption)
  * ``• Explored`` + ``└ Read|List|Search <target>``       -> Read / List / Search
  * ``• Calling|Called <server>.<method>(<args>)`` (+ ``└ {json}``), and the bare ``• Called``
    whose identity rides the next ``└ <server>.<method>(<args>)`` row (which wraps mid-token at
    codex's own column)                                          -> tool = the MCP method name
  * ``• Searching the web`` -> ``• Searched the web[ for <q>]``  -> WebSearch (running -> settled)
  * sub-agent lifecycle: ``• Spawned <uuid> (<model>)`` + ``└ <task>`` -> SpawnAgent,
    ``• Closed <uuid>`` -> CloseAgent, ``• Resuming`` -> ``• Resumed <uuid>`` + ``└ <state>``
    -> ResumeAgent, ``• Sent input to <uuid>`` + ``└ <msg>`` -> MessageAgent,
    ``• Waiting for <uuid|agents>`` -> ``• Finished waiting`` + ``└ [<uuid>: ]<result>``
    -> WaitAgent, and the goal-named forms ``• Started `<goal>``` / ``• Interacted with `<goal>```
    -> StartAgent / InteractAgent
  * ``• Viewed Image`` + ``└ <file>``                      -> ViewImage
  * ``• Updated Plan`` + ``└ <summary>`` (+ ✔/□ checklist)  -> UpdatePlan (checklist rows ignored)

REGION TERMINATION (the proof-run's second corruption): ANY new ``•``/``↳`` header — known or
NOT — closes the preceding tool's region, so an unknown shape's ``└`` row can never bleed into
the earlier row's status (live: `read -r line…` settled to `codex_apps.read_mcp_resour…`).

Best-effort by nature (the terminal shows summaries, not structured args); the durable record is
what the CLI printed.
"""
from __future__ import annotations

import re
from typing import List

from .codex_transcript import wrap_width

# ── a command header that WRAPPED (auditor finding, run 2026-07-19_0006 rework #4) ────────────
# The chat parser learned to DROP a wrapped gutter line together with its continuation rows, but
# dropping is only half the job: the card says the command belongs in tool_calls, and what landed
# there was the command TRUNCATED at the visual wrap column — `…--virtual-time-budget=8000
# --screens`, cut mid-flag, with `--screenshot=/tmp/…/shot.png about:blank` missing entirely. A
# truncated command recorded as fact is worse than no record: it reads like the whole thing.
#
# The same truncation applied to ``• Ran <cmd>`` (measured: a 395-char command recorded as 294)
# and to the inline MCP header (``• Called codex_apps.read_mcp_resource({…``), so the un-wrap is
# applied to ALL of them rather than only to the shape that was reported — one defect, three
# call sites.
#
# Rows are joined CHARACTER-EXACT, with no separator: the terminal broke the line mid-token, so
# `--screens` + `hot=/tmp/…` is `--screenshot=/tmp/…`. Inserting a space would corrupt the command
# just as surely as truncating it.
# ``│`` is in the stop set as well as being the body gutter below: a full-width header followed by
# a ``│`` row is a header followed by its command BODY, never a wrap continuation, and joining the
# two character-exact would splice the second command line onto the end of the first.
_CONT_STOP_RE = re.compile(r"^\s*[↳•●❯›└⎿⌐│]")

# ── the MULTI-LINE command body (auditor finding, rework #5) ──────────────────────────────────
# codex renders a multi-line shell script as a one-line header plus a ``│`` gutter::
#
#     • Ran set -e
#       │ python3 -m http.server 8099 > /tmp/codex_http_8099.log 2>&1 &
#       │ pid=$!
#       │ … +5 lines
#       └ worked pid=292101 bytes=277
#
# Only the header was recorded, so a real background-server command reached tool_calls as
# ``target: "set -e"`` — technically the first line, and misleading in exactly the way a
# wrap-truncated target is: it reads like the whole command.
#
# The visible body rows are appended, and codex's OWN ``… +N lines`` elision marker is kept
# rather than dropped. That marker is the honest part of the record: codex itself does not print
# the remaining lines, so no rule can recover them, and a target that silently ends after the
# visible rows would claim to be complete when it is not. Keeping the marker makes the record
# say what it actually is — the visible part of a longer command.
_CX_CMD_BODY_RE = re.compile(r"^\s*│\s?(.*)$")


def _unwrap_command_headers(rows: List[str]) -> List[str]:
    """Join each wrapped tool-command header with its continuation rows.

    Only rows that ARE a command header and that reached the capture's own wrap column are
    joined, so nothing else on the screen is touched. When the capture shows no evidence of
    wrapping (``wrap_width`` returns 0) this is the identity function.
    """
    width = wrap_width(rows)
    if not width:
        return rows
    out: List[str] = []
    i, n = 0, len(rows)
    while i < n:
        line = rows[i]
        is_header = _CX_BG_TERM_RE.match(line) or _CX_RAN_RE.match(line) \
            or _CX_MCP_RE.match(line)
        if is_header and len(line) >= width:
            j = i + 1
            while j < n and len(rows[j - 1]) >= width:
                nxt = rows[j]
                if not nxt.strip() or _CONT_STOP_RE.match(nxt):
                    break
                line += nxt
                j += 1
            out.append(line)
            i = j
            continue
        out.append(line)
        i += 1
    return out

# Bare tool line inside an assistant block (NOT prefixed with ●):
#   "  Write(snake.py)"   "  Bash(python3 -m py_compile snake.py)"   "  mcp__foo(args)"
_TOOL_BARE_RE = re.compile(
    r"^\s+(Bash|Read|Write|Edit|Glob|Grep|LS|WebFetch|WebSearch|"
    r"Task|Agent|NotebookRead|NotebookEdit|MultiEdit|"
    r"AskFollowupQuestion|TodoRead|TodoWrite|mcp__\w+)"
    r"\s*\(\s*(.*?)\s*\)\s*$"
)

# Result line: "  ⎿  Wrote 150 lines to snake.py"  or  "└ Wrote 150 lines to snake.py"
_RESULT_RE = re.compile(r"^\s*[└⎿⌐]\s+(.*)$")

# ── codex 0.14x rendered grammar (verified live) ─────────────────────────────────────────────────
#   ``• Ran <cmd>``                          a shell command   -> Bash, target=<cmd>, status=└ output
#   ``• Explored`` then ``  └ Read <file>``  a file read       -> Read, target=<file>
#   ``• Added <file> (+N -M)``               a file create     -> Write, target=<file>
#   ``• Edited <file> (+N -M)``              a file edit       -> Edit,  target=<file>
# (the diff body of a write is captured by codex_code_history; here we record the call itself.)
#   ``Waited for background terminal · <cmd>`` / ``↳ Interacted with background terminal · <cmd>``
#       codex driving a `/ps`-managed BACKGROUND process. The card names this line explicitly and
#       says where it belongs: the command is tool activity, so it is recorded here as a Bash call
#       rather than merely dropped from chat. Both the ↳-glyphed and the un-glyphed forms are
#       accepted (the live store holds far more of the un-glyphed kind), and the `·` separator is
#       required — that is what distinguishes the COMMAND echo from the progress-counter shape
#       (``Waiting for background terminal    47``), which carries no command and is pure chrome.
_CX_BG_TERM_RE = re.compile(
    r"^\s*[↳•●]?\s*(?:Waited for|Interacted with)\s+background terminal\s*·\s*(.+?)\s*$")
_CX_RAN_RE   = re.compile(r"^\s*[•●]\s*Ran\s+(.+?)\s*$")
_CX_WRITE_RE = re.compile(r"^\s*[•●]\s*(Added|Edited|Deleted)\s+(\S+)\s+\(\+\d+\s+-\d+\)")
_CX_READ_RESULT_RE = re.compile(r"^\s*[└⎿⌐]\s*Read\s+(.+?)\s*$")

# ── the 0.144x gutter (validation nro 4) ────────────────────────────────────────────────────────
# ANY ``•``/``●``/``↳`` row — a tool header OR a prose bullet — terminates the open tool region.
_CX_HEADER_ANY_RE = re.compile(r"^\s*[•●↳]\s")
# Multi-file write: the header names no file; each ``└ <path> (+a -b)`` sub-row is one call.
_CX_MULTI_HEAD_RE = re.compile(r"^\s*[•●]\s*(Added|Edited|Deleted)\s+\d+\s+files?\s+\(\+\d+\s+-\d+\)")
_CX_MULTI_FILE_RE = re.compile(r"^\s*[└⎿⌐]\s*(\S+)\s+\(\+\d+\s+-\d+\)\s*$")
# ``• Explored`` then ``└ Read|List|Search <target>``.
_CX_EXPLORED_RE = re.compile(r"^\s*[•●]\s*Explored\s*$")
_CX_EXPLORE_RESULT_RE = re.compile(r"^\s*[└⎿⌐]\s*(Read|List|Search)\s+(.+?)\s*$")
# MCP: inline ``• Calling|Called <server>.<method>(<args>)``; bare ``• Called`` with the identity
# on the ``└`` row (which wraps at codex's OWN narrower column — its continuation is joined).
_CX_MCP_RE = re.compile(r"^\s*[•●]\s*(?:Calling|Called)\s+([\w]+\.[\w.]+)\s*\((.*)$")
_CX_MCP_BARE_RE = re.compile(r"^\s*[•●]\s*(?:Calling|Called)\s*$")
_CX_MCP_IDENTITY_RE = re.compile(r"^\s*[└⎿⌐]\s*([\w]+\.[\w.]+)\s*\((.*)$")
# Web search: ``Searching`` (running) -> ``Searched the web[ for <q>]`` (settled).
_CX_WEB_RUN_RE = re.compile(r"^\s*[•●]\s*Searching the web\s*$")
_CX_WEB_DONE_RE = re.compile(r"^\s*[•●]\s*Searched the web(?:\s+for\s+(.+?))?\s*$")
# Sub-agent lifecycle (uuid forms + the goal-named backtick forms).
_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_CX_SPAWN_RE = re.compile(rf"^\s*[•●]\s*Spawned\s+({_UUID}(?:\s+\([^)]*\))?)\s*$")
_CX_CLOSE_RE = re.compile(rf"^\s*[•●]\s*Closed\s+({_UUID})\s*$")
_CX_RESUMING_RE = re.compile(rf"^\s*[•●]\s*Resuming\s+({_UUID})\s*$")
_CX_RESUMED_RE = re.compile(rf"^\s*[•●]\s*Resumed\s+({_UUID})\s*$")
_CX_SENT_RE = re.compile(rf"^\s*[•●]\s*Sent input to\s+({_UUID})\s*$")
_CX_WAITING_RE = re.compile(rf"^\s*[•●]\s*Waiting for\s+({_UUID}|agents)\s*$")
_CX_FINISHED_RE = re.compile(r"^\s*[•●]\s*Finished waiting\s*$")
_CX_FINISHED_RESULT_RE = re.compile(rf"^\s*[└⎿⌐]\s*(?:({_UUID}):\s*)?(.*)$")
_CX_START_RE = re.compile(r"^\s*[•●]\s*Started\s+`([^`]+)`")
_CX_INTERACT_RE = re.compile(r"^\s*[•●]\s*Interacted with\s+`([^`]+)`")
# Read-only renders.
_CX_VIEW_IMG_RE = re.compile(r"^\s*[•●]\s*Viewed Image\s*$")
_CX_PLAN_RE = re.compile(r"^\s*[•●]\s*Updated Plan\s*$")
# Plan checklist rows are plan CONTENT, never calls.
_CX_CHECKLIST_RE = re.compile(r"^\s*[✔□]\s+")
# Numbered diff rows belong to code_history, not to a status.
_CX_DIFF_ROW_RE = re.compile(r"^\s*\d+\s+[+-]")

_WRITE_TOOL = {"Added": "Write", "Edited": "Edit", "Deleted": "Delete"}


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each tool call visible in the screen lines, in order.

    Handles both the legacy bare ``Write(snake.py)`` grammar and codex 0.14x's full gutter
    (``• Ran``/``• Added|Edited|Deleted``/``• Explored``/MCP/web-search/sub-agent/plan/image)."""
    out: list = []
    pending = None
    pending_is_cmd = False     # `pending` came from a command header, so a `│` body belongs to it
    pending_json = False       # `pending` is a bare-form MCP call: the next JSON row is its status
    awaiting = None            # a header whose IDENTITY rides the next `└` row:
                               #   "explored" | "mcp_bare" | "view_image" | "plan" | "finished"
    multi = None               # inside a multi-file write block: "Write" | "Edit" | "Delete"

    def _flush():
        nonlocal pending, pending_is_cmd, pending_json
        if pending:
            out.append(pending)
            pending = None
        pending_is_cmd = pending_json = False

    def _close_region():
        # ANY new header — known or not — closes the preceding tool's region (the bleed fix).
        nonlocal awaiting, multi
        _flush()
        awaiting = multi = None

    # Re-join any command header the terminal broke across rows BEFORE matching, so the recorded
    # target is the command codex actually ran rather than its first screen-width worth.
    rows = _unwrap_command_headers([str(l).rstrip() for l in (lines or [])])
    i, n = 0, len(rows)
    while i < n:
        line = rows[i]

        # ── region termination: any new `•`/`●`/`↳` row closes what came before ──
        if _CX_HEADER_ANY_RE.match(line):
            _close_region()

            # ── codex 0.14x ──────────────────────────────────────────────────
            m = _CX_BG_TERM_RE.match(line)        # Waited for background terminal · <cmd>
            if m:
                pending = {"tool": "Bash", "target": m.group(1).strip(), "status": ""}
                pending_is_cmd = True
                i += 1
                continue
            m = _CX_RAN_RE.match(line)            # • Ran <cmd>  (status filled by the next └ output)
            if m:
                pending = {"tool": "Bash", "target": m.group(1).strip(), "status": ""}
                pending_is_cmd = True
                i += 1
                continue
            m = _CX_MULTI_HEAD_RE.match(line)     # • Edited 2 files (+0 -6) — rows ride the sub-rows
            if m:
                multi = _WRITE_TOOL[m.group(1)]
                i += 1
                continue
            m = _CX_WRITE_RE.match(line)          # • Added/Edited/Deleted <file> (+N -M)
            if m:
                out.append({"tool": _WRITE_TOOL[m.group(1)],
                            "target": m.group(2).strip(), "status": ""})
                i += 1
                continue
            if _CX_EXPLORED_RE.match(line):       # • Explored  (identity on the └ row)
                awaiting = "explored"
                i += 1
                continue
            m = _CX_MCP_RE.match(line)            # • Calling|Called <server>.<method>(<args>)
            if m:
                args = m.group(2).strip()
                if args.endswith(")"):
                    args = args[:-1].rstrip()     # the call's own closing paren, never content
                pending = {"tool": m.group(1), "target": args, "status": ""}
                i += 1
                continue
            if _CX_MCP_BARE_RE.match(line):       # • Called   (identity on the └ row)
                awaiting = "mcp_bare"
                i += 1
                continue
            if _CX_WEB_RUN_RE.match(line):        # • Searching the web
                out.append({"tool": "WebSearch", "target": "", "status": ""})
                i += 1
                continue
            m = _CX_WEB_DONE_RE.match(line)       # • Searched the web[ for <q>]
            if m:
                out.append({"tool": "WebSearch", "target": (m.group(1) or "").strip(),
                            "status": "Searched the web"})
                i += 1
                continue
            m = _CX_SPAWN_RE.match(line)          # • Spawned <uuid> (<model>)  (status = └ task)
            if m:
                pending = {"tool": "SpawnAgent", "target": m.group(1).strip(), "status": ""}
                i += 1
                continue
            m = _CX_CLOSE_RE.match(line)          # • Closed <uuid>
            if m:
                out.append({"tool": "CloseAgent", "target": m.group(1), "status": ""})
                i += 1
                continue
            m = _CX_RESUMING_RE.match(line)       # • Resuming <uuid>
            if m:
                out.append({"tool": "ResumeAgent", "target": m.group(1), "status": ""})
                i += 1
                continue
            m = _CX_RESUMED_RE.match(line)        # • Resumed <uuid>  (status = └ state)
            if m:
                pending = {"tool": "ResumeAgent", "target": m.group(1), "status": ""}
                i += 1
                continue
            m = _CX_SENT_RE.match(line)           # • Sent input to <uuid>  (status = └ message)
            if m:
                pending = {"tool": "MessageAgent", "target": m.group(1), "status": ""}
                i += 1
                continue
            m = _CX_WAITING_RE.match(line)        # • Waiting for <uuid|agents>
            if m:
                out.append({"tool": "WaitAgent", "target": m.group(1), "status": ""})
                i += 1
                continue
            if _CX_FINISHED_RE.match(line):       # • Finished waiting  (identity on the └ row)
                awaiting = "finished"
                i += 1
                continue
            m = _CX_START_RE.match(line)          # • Started `<goal>` [· <suffix>]
            if m:
                out.append({"tool": "StartAgent", "target": m.group(1).strip(), "status": ""})
                i += 1
                continue
            m = _CX_INTERACT_RE.match(line)       # • Interacted with `<goal>`
            if m:
                out.append({"tool": "InteractAgent", "target": m.group(1).strip(), "status": ""})
                i += 1
                continue
            if _CX_VIEW_IMG_RE.match(line):       # • Viewed Image  (identity on the └ row)
                awaiting = "view_image"
                i += 1
                continue
            if _CX_PLAN_RE.match(line):           # • Updated Plan  (identity on the └ row)
                awaiting = "plan"
                i += 1
                continue
            i += 1
            continue

        # ── non-header rows ──────────────────────────────────────────────────
        # ── legacy bare-tool grammar ─────────────────────────────────────────
        m = _TOOL_BARE_RE.match(line)
        if m:
            _close_region()
            pending = {"tool": m.group(1), "target": m.group(2).strip(), "status": ""}
            i += 1
            continue
        # Multi-line command body: `│ <line>` rows continue the header's command.
        m = _CX_CMD_BODY_RE.match(line)
        if m and pending is not None and pending_is_cmd:
            body = m.group(1).rstrip()
            if body:
                pending["target"] = pending["target"] + "\n" + body
            i += 1
            continue

        # Plan checklist rows are content, never calls; numbered diff rows belong to code_history.
        if _CX_CHECKLIST_RE.match(line) or _CX_DIFF_ROW_RE.match(line):
            i += 1
            continue

        r = _RESULT_RE.match(line)
        if r:
            body = r.group(1).strip()
            if multi is not None:
                fm = _CX_MULTI_FILE_RE.match(line)     # └ <path> (+a -b) — one call per file
                if fm:
                    out.append({"tool": multi, "target": fm.group(1).strip(), "status": ""})
                    i += 1
                    continue
                multi = None                             # a non-file └ row ends the multi block
            if awaiting == "explored":
                em = _CX_EXPLORE_RESULT_RE.match(line)
                if em:
                    out.append({"tool": em.group(1), "target": em.group(2).strip(), "status": ""})
                awaiting = None
                i += 1
                continue
            if awaiting == "mcp_bare":
                im = _CX_MCP_IDENTITY_RE.match(line)
                if im:
                    tool, args = im.group(1), im.group(2).strip()
                    # The identity row wraps at codex's OWN column: join deeper-indented
                    # continuation rows (character-exact after the indent) until the call closes.
                    j = i + 1
                    while not args.rstrip().endswith(")") and j < n and j - i <= 3:
                        nxt = rows[j]
                        if not nxt.strip() or _CX_HEADER_ANY_RE.match(nxt) \
                                or _RESULT_RE.match(nxt):
                            break
                        args += nxt.strip()
                        j += 1
                    if args.endswith(")"):
                        args = args[:-1].rstrip()  # the call's own closing paren, never content
                    pending = {"tool": tool, "target": args, "status": ""}
                    pending_json = True
                    i = j
                    awaiting = None
                    continue
                awaiting = None
                i += 1
                continue
            if awaiting == "view_image":
                out.append({"tool": "ViewImage", "target": body, "status": ""})
                awaiting = None
                i += 1
                continue
            if awaiting == "plan":
                out.append({"tool": "UpdatePlan", "target": body, "status": ""})
                awaiting = None
                i += 1
                continue
            if awaiting == "finished":
                fm = _CX_FINISHED_RESULT_RE.match(line)
                uuid, result = fm.group(1), fm.group(2).strip()
                out.append({"tool": "WaitAgent",
                            "target": uuid or ("agents" if "agents" in result else ""),
                            "status": result})
                awaiting = None
                i += 1
                continue
            # Result line → status of the pending tool (a `• Ran`'s output, or a legacy ⎿ summary).
            if pending and not pending["status"]:
                pending["status"] = body[:120]
            i += 1
            continue

        # A bare-form MCP call's JSON result: the first non-└ row starting with `{`. Any other
        # content row ends the wait (the JSON may never render) and falls through normally.
        if pending is not None and pending_json:
            if line.strip().startswith("{"):
                pending["status"] = line.strip()[:120]
                pending_json = False
                i += 1
                continue
            if line.strip():
                pending_json = False

        # Any other row ends a multi-file block (its sub-rows and diffs are consumed above).
        if line.strip():
            multi = None
        i += 1
    _flush()
    return out
