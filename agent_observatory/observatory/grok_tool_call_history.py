"""Extract Grok (xAI Build CLI) TOOL CALLS from the terminal screen render (independent — no agent
storage). BEST-EFFORT by necessity.

Unlike every other agent, Grok's synchronized-update TUI shows no stable ``● Tool`` gutter. Live
signals (2026-07-19 probe) are:

  * the in-progress write header ``◆ Creating snake.py`` (inside a box)
  * the final prose announcement ``Created snake.py — …`` / ``Wrote snake.py``
  * the settled shell row ``◆ Run <description>  [hooks: N]`` -> tool=Bash (``_SHELL_RE`` below)
  * other tool rows ``◆ List .`` / ``◆ Read x.py (…)`` / ``◆ Search …`` (lifecycle hooks — still
    ignored here; only the shell branch was missing, train card 2026-08-01_0003)

File-mutation announcements become Write/Edit tool calls. The verb must sit at line start
(after optional box edge / ◆) and be followed by a filename-looking token so ordinary prose
("Created a plan") never matches. Settled shell rows become Bash tool calls — the branch that
was never written (the 2026-07-31_0004 defect: a grok pane that RUNS checks but writes no file
recorded ZERO tool calls); both its anchors (``◆`` marker + ``[hooks: N]`` suffix) are
mandatory so prose that opens with "Run" ("Run it", then the command on the next line) never
matches either.

THE EXECUTED-TOOL LEDGER (validation nro 7, run 2026-07-26_0002 — the card's §4c defect).
Grok renders the tools it actually ran as a BOX-DRAWING TABLE::

    ┌──────────────────────┬──────────┬────────────────────────┐
    │ Tool                 │ Result   │ Note                   │
    ├──────────────────────┼──────────┼────────────────────────┤
    │ web_search           │ ✅       │ 200 OK meaning …       │
    │ search_tool (tasks)  │ ✅       │ schemas only …         │
    └──────────────────────┴──────────┴────────────────────────┘

The file-mutation rules above capture NONE of it, so the store was dead for every tool that is
not a file write (operator evidence 2026-07-24, ``pane_logs/closed/7e6cd560efca.log``: eight
named tools, zero stored rows; re-verified live this run on pane 45119faee24c, whose ledger
listed twenty). ``_table_calls`` below parses it, and the parse is written for the WORST render
this TUI produces, not the tidy one:

  * **Smear.** A synchronized-update repaint lands the whole table on effectively ONE captured
    line — rows are not newline-separated, they run together with their ``├──┼──┤`` separators
    embedded. Every capture line is therefore CONCATENATED into one blob first, which also
    rejoins a row the screen wrapped mid-cell (``… (gra`` + ``ceful) …``).
  * **Row separators are the row boundary**, not newlines: the blob is split on box RULE runs.
  * **Decoration inside the cells.** Grok paints its right-edge scrollbar/braille column straight
    through the smeared row, and leaks spinner glyphs into text (``ks (6required⠹ keys only``);
    those glyphs are stripped from every cell.
  * **A column-truncated tool name WRAPS** to the next visual row (``search_tool (example-mcp-``
    + ``vault)``); ``_rejoin_wrapped_name`` glues it back.

Two guards keep the parse honest:

  * Only a row from a table with a ``Tool`` HEADER, or whose first cell is an identifier-shaped
    tool name, is emitted — an arbitrary data table grok prints for the user stays out.
  * The ``MCP shapes (no execute)`` listing below the ledger (``• tasks__list — no required
    params``) is grok DOCUMENTING schemas, not executing them. It is bullet prose, not a table
    row, so it produces zero rows by construction — the card's trap.

RENDER-CHURN TOLERANCE + OBSERVABILITY (train card 2026-07-30_0002). Under repaint pressure
grok's feed drops characters mid-word — live 2026-07-29 (pane b668d53dd869) a whole 64-minute
coding turn left TWO tool rows because every later frame was too corrupt to parse, and the
drops were SILENT. Two rules now hold:

  * a write/edit announcement is still recognised when its verb lost a character to the churn
    (``Cr ated fix.py`` — the drop renders as a blank cell). The filename anchor stays
    mandatory, so prose still cannot match.
  * a frame that carries ledger-shaped debris (box rules + cells) but yields NO parseable row
    is never dropped silently: it is counted in ``frame_stats()`` and logged. The drop is
    observable, per feedback_observability_over_silent_fallback.

Stdlib only, no I/O.
"""
from __future__ import annotations

import logging
import re
from typing import List

log = logging.getLogger(__name__)

_FILE = r"([\w./-]+\.[A-Za-z0-9]{1,6})"
_LEAD = r"^(?:[│┃]\s*)?(?:[◆›]\s+)?"
_WRITE_RE = re.compile(
    _LEAD + r"(?:Created|Wrote|Saved|Added|Creating)\s+" + _FILE + r"\b"
)
_EDIT_RE = re.compile(
    _LEAD + r"(?:Updated|Edited|Modified|Changed)\s+" + _FILE + r"\b"
)

# Grok's write ANNOUNCEMENT does not keep one shape. The verb-first forms above ("Created x.py",
# "Wrote x.py") are only some of what it says; live 2026-07-26 the same request produced
# "Writing a polished pygame worm game to worm_r2.py.", "worm_r2.py is ready — a classic pygame
# game", "Small terminal worm game is ready: worm_small.py" and "Done. Small classic worm game is
# at worm_classic.py." — none of which the verb-first rules see. That matters most exactly where
# the rest of the evidence is thinnest: at the board geometry (122x43) grok's ``◆ Creating <file>``
# box and its numbered preview scroll past between two sweeps, so the announcement is the ONLY
# surviving trace of the write, and without these the write left NO record at all.
#
# Each form is anchored so ordinary prose cannot match: the sentence must OPEN with the
# announcement (or the filename itself), and a filename-looking token must sit in the slot the
# form puts it in.
_ANNOUNCE_RES = (
    # "Writing a polished pygame worm game to worm_r2.py."
    re.compile(r"^(?:Writing|Saving|Adding)\b[^.]{0,80}?\bto\s+" + _FILE + r"\b"),
    # "worm_r2.py is ready — a classic pygame game"
    re.compile(r"^" + _FILE + r"\s+is\s+(?:ready|written|created|saved|done)\b"),
    # "Small terminal worm game is ready: worm_small.py"
    re.compile(r"^[^:]{0,80}\bis\s+(?:ready|written|created|saved)\s*[:—-]\s*" + _FILE + r"\b"),
    # "Done. Small classic worm game is at worm_classic.py." / "Done — worm.py is a small game."
    re.compile(r"^Done[.\s—-]+[^.]{0,80}?\bis\s+(?:at|in)\s+" + _FILE + r"\b"),
    re.compile(r"^Done\s*[.—-]+\s*" + _FILE + r"\b"),
)


def _announced_file(s: str):
    """The file named by one of grok's write-announcement sentences, else None."""
    for rx in _ANNOUNCE_RES:
        m = rx.match(s)
        if m:
            return m.group(1)
    return None


# --- shell command rows -------------------------------------------------------
# The settled shell render is ONE line: ``◆ Run <description>  [hooks: N]`` (optionally behind
# a box edge ``┃``; live 2026-07-19 fixture and 2026-08-01 panes). Grok prints the model's
# one-line description of the command in the arg slot, not the literal argv — that text is
# still the command's durable trace, the same slot claude's collapsed ``Ran 1 shell command``
# row and kimi's ``$ <cmd>`` line fill, so it records the same way: tool=Bash, target=the
# command text, one row per invocation.
#
# TWO anchors, both MANDATORY — the ``◆``/``›`` tool marker AND the ``[hooks: N]`` suffix:
# grok's own reply prose can OPEN with "Run" (live 2026-08-01: the reply ended "Run it" then
# printed ``./venv/bin/python crumb_worm.py`` on the next line), so a bare ``Run …`` rule
# would file prose as a shell call — the exact trap ``test_announcement_shapes_do_not_fire_on_
# ordinary_prose`` pins for the write path. The in-progress smear (``<desc>… 0.0s`` beside a
# braille spinner, no [hooks:] tag) never matches: a call records once, settled. Trailing
# scrollbar/braille decor after the hooks tag is tolerated (grok paints its right-edge
# decoration through rows under repaint pressure, same as the ledger smear below).
_SHELL_RE = re.compile(
    r"^(?:[│┃]\s*)?[◆›]\s+Run\s+(\S(?:.*\S)?)\s+\[hooks:\s*\d+\][█░▒▓⠀-⣿\s]*$"
)


# --- render-churn tolerance + observability ------------------------------------
_WRITE_VERBS = ("Created", "Wrote", "Saved", "Added", "Creating")
_EDIT_VERBS = ("Updated", "Edited", "Modified", "Changed")
#: A verb the churn thinned: one character dropped (it renders as a blank cell — live
#: 2026-07-29 ``prun s`` / ``dir ctory`` / ``del tes``), so the verb arrives as one token or
#: two short fragments. The filename anchor right after it is unchanged and stays mandatory.
_THIN_RE = re.compile(_LEAD + r"([A-Za-z]{2,6}(?: [A-Za-z]{1,6})?)\s+" + _FILE + r"\b")

#: Cumulative per-process observability for the frames this extractor could not (fully) read.
_STATS = {
    "frames": 0,                     # every extract_tool_calls call
    "degraded_ledger_frames": 0,     # ledger-shaped debris on screen, ZERO rows parseable
    "deferred_half_painted": 0,      # a result cell caught mid-paint; left for the next sweep
    "degraded_verb_recoveries": 0,   # a write/edit recognised through a character-dropped verb
}


def frame_stats() -> dict:
    """A copy of the cumulative frame counters — the visible record of silent-drop risk."""
    return dict(_STATS)


def _reset_stats() -> None:
    """Zero the counters. Test isolation; production never needs it."""
    for k in _STATS:
        _STATS[k] = 0


def _thinned_verb(token: str):
    """The intact verb ``token`` is a character-dropped render of, else None: same first
    letter, at most two characters missing, and the remainder a subsequence of the verb
    (``Cr ated`` → ``Created``). Anything looser would let prose in."""
    word = token.replace(" ", "")
    for verb in _WRITE_VERBS + _EDIT_VERBS:
        if len(word) < len(verb) - 2 or len(word) >= len(verb) or word[0] != verb[0]:
            continue
        it = iter(verb)
        if all(ch in it for ch in word):
            return verb
    return None


def _degraded_verb_file(s: str):
    """``(kind, file)`` for a write/edit announcement whose verb the churn thinned, else None."""
    m = _THIN_RE.match(s)
    if not m:
        return None
    verb = _thinned_verb(m.group(1))
    if verb is None:
        return None
    return ("Write" if verb in _WRITE_VERBS else "Edit"), m.group(2)


def _ledger_debris_rows(lines: List[str]) -> int:
    """The number of multi-cell table rows a frame carries WITHOUT any row being parseable —
    ledger-shaped debris (box rules + cells) that survived no classification. 0 for prose, for
    tables without rules, and for empty cells-only smears."""
    blob = "".join(_DECOR_RE.sub("", _ESC_RE.sub("", str(l))).strip() for l in (lines or []))
    if "│" not in blob or not _RULE_RE.search(blob):
        return 0
    rows = 0
    pos = 0
    for m in _RULE_RE.finditer(blob):
        rows += sum(1 for r in _split_rows(_cells(blob[pos:m.start()]))
                    if len([c for c in r if c]) >= 2)
        pos = m.end()
    rows += sum(1 for r in _split_rows(_cells(blob[pos:]))
                if len([c for c in r if c]) >= 2)
    return rows

# --- the executed-tool ledger table ------------------------------------------------------
#: Decoration grok paints INTO a smeared row: the right-edge scrollbar column and any braille
#: spinner frame. Removed from the blob before the cells are read.
_DECOR_RE = re.compile(r"[█░▒▓⠀-⣿]")
#: Leaked ANSI/CSI artifacts (same shapes ``grok_transcript`` strips), including the bare
#: cursor-position form whose ESC was dropped.
_ESC_RE = re.compile(r"\x1b\[[\d;?]*[A-Za-z]|\[[\d;?]{1,}[mhlKJHf]")
#: A box RULE run — the ``├───┼───┤`` row separator and the ``┌─┬─┐`` / ``└─┴─┘`` borders. The
#: junction glyphs are captured so a closing border can disarm the table.
_RULE_RE = re.compile(r"[├└┌┐┘┤┬┴┼]?[─━═]{2,}(?:[┼┤┬┴┐┘├└┌][─━═]{2,})*[┼┤┬┴┐┘├└┌]?")
#: The first header cell of ANY tool table grok draws.
_HEADER_CELLS = {"tool", "tools", "tool call", "tool calls"}
#: The header cell that makes such a table the EXECUTED ledger. Grok also draws a "Still
#: intentionally skipped" table headed ``│ Tool │ Why │`` listing tools it did NOT run (operator
#: capture 2026-07-24, the same panel as the MCP-shapes listing) — a RESULT column is what
#: separates "these ran" from "these did not", so only the former arms row capture.
_RESULT_HEADERS = {"result", "results", "status", "outcome"}
#: A tool-name-shaped first cell — the fallback for a ledger whose header has scrolled out of
#: the capture, which is the NORMAL case at production geometry: at 122x43 the header sits 25
#: rows above the last row, so a sweep that catches the table's tail never sees it (live
#: 2026-07-26, pane c6583807375f). Grok names a row after what it ran, and that is always
#: lower-case tool identifiers — often several joined by ``/`` or ``+`` ("scheduler_create /
#: list / delete", "spawn_subagent + get_command_or_subagent_output", "destructive rm -rf
#: _tool_smoke"). A capitalised sentence (a data table's "Arrow keys / WASD", "Athens") is not.
_TOOLNAME_RE = re.compile(r"^[a-z_][\w.,*+/() -]{1,79}$")
#: …and, for that headerless fallback ONLY, the second anchor: one of the row's remaining cells
#: must read like an outcome. A "Why" table's prose reason ("Durable jobs", "Session UI mode",
#: "Cost + assets") never does — which is what keeps the card's MCP-shapes trap shut even when
#: that table's own header has scrolled away too.
_RESULTISH_RE = re.compile(
    r"^(?:[✅✓✔❌✗✘⚠⚡]|ok\b|okay\b|success|done|pass(?:ed)?\b|fail|error|expected-fail)",
    re.IGNORECASE,
)
#: A continuation fragment of a name the column width cut in half (``vault)``).
_CONT_RE = re.compile(r"^[a-z0-9][\w.-]*\)?$")
#: The bare name, without its parenthetical argument — the ``tool`` field.
_BARE_NAME_RE = re.compile(r"^([^(]+?)\s*\(")
#: A result cell caught MID-PAINT. The ledger is drawn cell by cell, so a sweep can land on a
#: half-written result — live 2026-07-26 (pane de1c56bca12c) `search_replace` was stored twice,
#: once as `OK (` and once as the finished `OK (probe-v1 → probe-v2)`, because the store hashes
#: tool+target+status and saw two different rows. A cell left with an unclosed parenthesis or
#: hanging on a connector is that half-written render: it is skipped, and the next sweep — the
#: table stays on screen after the turn ends — records the row once, complete.
_DANGLING_END_RE = re.compile(r"[→+,\-–—/:;]$")


def _cells(segment: str) -> list:
    """Split one inter-rule segment into cells, PRESERVING the structure that says which column
    a fragment came from.

    Two different empty things live between two ``│`` glyphs and they mean opposite things:

      * a ZERO-length gap is the SEAM where the capture's line join glued one row's closing
        border straight onto the next row's opening one (``… │`` + ``│ …`` → ``││``) — a row
        boundary;
      * a WHITESPACE-only gap is a real BLANK CELL of one row — the padding of a column that
        this row leaves empty, which is exactly what a wrapped continuation row looks like.

    So the seam is returned as ``None`` and a blank cell as ``""``; the parts outside the outer
    borders are dropped.
    """
    if "│" not in segment:
        return []
    parts = segment.split("│")[1:-1]
    return [None if p == "" else re.sub(r"\s+", " ", p).strip() for p in parts]


def _half_painted(cell: str) -> bool:
    """True for a result cell the render had not finished writing (see ``_DANGLING_END_RE``)."""
    return cell.count("(") > cell.count(")") or bool(_DANGLING_END_RE.search(cell))


def _split_rows(cells: list) -> list:
    """Cut a segment's cells into ROWS at the seams (blank cells stay inside their row)."""
    rows, cur = [], []
    for c in cells:
        if c is None:
            if cur:
                rows.append(cur)
            cur = []
        else:
            cur.append(c)
    if cur:
        rows.append(cur)
    return rows


def _glue(head: str, frag: str) -> str:
    """Join a cell to the fragment the column width pushed onto the next visual row.

    Grok truncates at the column edge, mid-token as often as not (``… / x_`` + ``thread_fetch``,
    ``search_tool (example-mcp-`` + ``vault)``), so the default is a seamless join; a fragment
    that follows a completed word gets its space back.
    """
    if not head:
        return frag
    return head + frag if head[-1].isalnum() or head[-1] in "-_/(." else head + " " + frag


def _rejoin_wrapped_name(cells: list) -> tuple:
    """Glue back a tool name that wrapped into the SAME row's next cell.

    ``│ search_tool (example-mcp- │ vault) │`` is ONE name. The join only fires while the name
    is visibly incomplete — an unclosed parenthesis (then the fragment must close it) or a
    trailing hyphen — so a normal row's result cell is never absorbed.
    """
    name, rest = cells[0], []
    for c in cells[1:]:
        open_paren = name.count("(") > name.count(")")
        if open_paren and c.endswith(")") and _CONT_RE.match(c):
            name += c
            continue
        if not open_paren and name.endswith("-") and _CONT_RE.match(c):
            name += c
            continue
        rest.append(c)
    return name, rest


def _table_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for every row of grok's executed-tool ledger."""
    blob = "".join(_DECOR_RE.sub("", _ESC_RE.sub("", str(l))).strip() for l in (lines or []))
    if "│" not in blob:
        return []
    # 1. cut the blob into ROWS on the box rules and the seams, keeping the table CLOSES in
    #    order (a bottom border ends a table; the next one is classified on its own header).
    events: list = []
    pos = 0
    for m in _RULE_RE.finditer(blob):
        events += [("row", r) for r in _split_rows(_cells(blob[pos:m.start()]))]
        if any(ch in m.group(0) for ch in "└┘┴"):
            events.append(("close", None))
        pos = m.end()
    events += [("row", r) for r in _split_rows(_cells(blob[pos:]))]

    # 2. read the rows a Tool/Result header (or a tool-shaped name + an outcome) vouches for.
    out: list = []
    table = None      # None = no header seen yet | "ledger" (rows count) | "other" (they don't)
    last = None       # the row just emitted — a continuation row belongs to it
    for kind, row in events:
        if kind == "close":
            table, last = None, None
            continue
        filled = [i for i, c in enumerate(row) if c]
        if not filled:
            continue
        # A row with ONE filled cell inside a multi-column layout is the tail of the row above,
        # pushed down by the column width. Its INDEX says which cell it continues.
        if len(filled) == 1 and len(row) > 1 and last is not None:
            frag = row[filled[0]]
            if filled[0] == 0:
                last["target"] = _glue(last["target"], frag)
                bare = _BARE_NAME_RE.match(last["target"])
                last["tool"] = (bare.group(1) if bare else last["target"]).strip()
            else:
                last["status"] = _glue(last["status"], frag)
            continue
        cells = [row[i] for i in filled]
        if len(cells) < 2:
            last = None
            continue
        name, rest = _rejoin_wrapped_name(cells)
        if name.lower() in _HEADER_CELLS:
            # A Tool header classifies the table it opens — for the whole table, not one row.
            table = "ledger" if any(c.lower() in _RESULT_HEADERS for c in rest) else "other"
            last = None
        elif rest and (table == "ledger" or
                       (table is None and _TOOLNAME_RE.match(name)
                        and any(_RESULTISH_RE.match(c) for c in rest))):
            status = next((c for c in reversed(rest) if c), "")
            if _half_painted(status):
                _STATS["deferred_half_painted"] += 1
                last = None            # a mid-paint result: let the next sweep record it whole
                continue
            bare = _BARE_NAME_RE.match(name)
            last = {
                "tool": (bare.group(1) if bare else name).strip(),
                "target": name,
                "status": status,
            }
            out.append(last)
        else:
            last = None
    return out


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each file mutation Grok announces, each settled
    shell command (``◆ Run … [hooks: N]`` -> Bash), plus every row of its executed-tool
    ledger table."""
    _STATS["frames"] += 1
    out: list = []
    seen: set = set()

    def add(tool: str, target: str, status: str) -> None:
        key = (tool, target)
        if key in seen:
            return
        seen.add(key)
        out.append({"tool": tool, "target": target, "status": status})

    for raw in lines or []:
        s = str(raw).strip()
        m = _WRITE_RE.match(s)
        if m:
            add("Write", m.group(1), "")
            continue
        m = _EDIT_RE.match(s)
        if m:
            add("Edit", m.group(1), "")
            continue
        m = _SHELL_RE.match(s)
        if m:
            add("Bash", m.group(1), "")
            continue
        announced = _announced_file(s)
        if announced:
            add("Write", announced, "")
            continue
        degraded = _degraded_verb_file(s)
        if degraded:
            _STATS["degraded_verb_recoveries"] += 1
            add(degraded[0], degraded[1], "")
    for row in _table_calls(lines):
        add(row["tool"], row["target"], row["status"])
    if not out:
        debris = _ledger_debris_rows(lines)
        if debris:
            # A ledger was visibly on screen and NONE of it parsed. Never silent: count + log.
            _STATS["degraded_ledger_frames"] += 1
            log.warning("grok tool-call frame too corrupt to parse: %d ledger row(s) of "
                        "debris skipped (frame %d)", debris, _STATS["frames"])
    return out
