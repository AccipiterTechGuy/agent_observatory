"""Extract opencode TOOL CALLS from the terminal screen render (independent — no JSONL/db).

opencode wraps every tool/code/user block in a ``┃`` (U+2503) left gutter; the first content line
of a block identifies the tool:

  * Write  -> ``# Wrote <file>``             -> tool=Write,  target=<file>
  * Write  -> ``← Write <file>``             -> tool=Write,  target=<file>  (the arrow render)
  * Edit   -> ``← Edit <file>``              -> tool=Edit,   target=<file>
  * Read   -> ``→ Read <file>``              -> tool=Read,   target=<file>
  * Search -> ``✱ Glob "*.py" in . (100 matches)``
                                             -> tool=Glob,   target=``"*.py" in .``,
                                                status=``100 matches``
  * Shell  -> ``$ <command>``                -> tool=Bash,   target=<command> (wrapped rows
                                                joined); status = the first content line AFTER
                                                the block's bars-only/blank separator

A ``#``-prefixed line is ONLY a tool when its first word is a known verb
(``Wrote | Created | Edit | Read | Updated | MultiEdit | NotebookEdit | Write``). Other ``#``
lines — e.g. ``# Compile hello.py to verify`` — are descriptive TITLES printed right before a
``$`` shell command. They are not tool calls; the Bash tool comes from the ``$ <command>`` line.

The glyphs ``#``, ``←``, ``$`` are opencode's icons. We anchor on the verb / ``$``, not the icon
shape — the regex allows the leading icon + whitespace before the verb.

Best-effort by nature (the terminal shows summaries, not structured args); the durable record is
what the CLI printed.
"""
from __future__ import annotations

import re
from typing import List

from observatory import opencode_screen

_GUTTER_RE = re.compile(r"^\s*┃\s*")
#: The bar ALONE — the spacing after it is CONTENT COLUMN information the sidebar
#: rule needs (see ``_strip_gutter``), so it must not be eaten before that rule runs.
_GUTTER_BAR_RE = re.compile(r"^\s*┃")

# After stripping the gutter, the tool header is one of:
#   "# Wrote hello.py"          -> verb in _TOOL_VERBS, then file
#   "← Edit hello.py"           -> Edit
#   "$ python3 -m py_compile …" -> Bash
_TOOL_VERBS = ("Wrote", "Created", "Edit", "Read", "Updated", "MultiEdit", "NotebookEdit", "Write")

_HEADER_RE = re.compile(
    r"^#\s+(" + "|".join(_TOOL_VERBS) + r")\s+(.+?)\s*$"
)
#: The ARROW header — opencode's other render of the same file tools: `← Edit <file>`,
#: `← Write <file>`, `→ Read <file>`. It used to be pinned to `← Edit` alone, and that cost a
#: whole tool call live: validation nro 6 (run 2026-07-26_0001) watched the worm game land as
#: `← Write itsy_worm.py` — matched by neither the `#` rule nor the Edit-only arrow rule — so the
#: Write call was recorded NOWHERE and its body never reached the code-history store either.
#: The arrow is an icon, the VERB is the identity: same verb set as the `#` render.
_ARROW_HEADER_RE = re.compile(
    r"^[←→]\s+(" + "|".join(_TOOL_VERBS) + r")\s+(.+?)\s*$"
)
_BASH_HEADER_RE = re.compile(r"^\$\s+(.+)$")
#: The SEARCH-tool row — `✱ Glob "*.py" in . (100 matches)` / `✱ Grep "def main" in . (67
#: matches)`. opencode renders its non-mutating search tools as a single self-contained row:
#: glyph, verb, arguments, and the result in trailing parentheses. Live nro 6: three such calls
#: (Glob, Grep) were displayed and NONE reached the store, because every rule here wanted a
#: `#`/`←`/`$` header. The trailing `(…)` is the call's RESULT, so it becomes the status and the
#: row settles in one sweep.
_SEARCH_ROW_RE = re.compile(r"^✱\s+([A-Z][A-Za-z]*)\s+(.+?)\s*$")
_SEARCH_RESULT_RE = re.compile(r"^(.*?)\s*\(([^()]*)\)\s*$")
#: A command fragment that CANNOT be the whole command because it ends on a shell continuation
#: token — the next rendered row is the rest of it, not its output (see the join below).
_CONTINUES_RE = re.compile(r"(?:&&|\|\||\||\\)\s*$")


def _incomplete(cmd: str) -> bool:
    r"""True when a rendered ``$ <cmd>`` fragment CANNOT be the whole command, so the row below it
    is the rest of it rather than its output.

    Two signals, and both have to survive the fact that opencode SOMETIMES omits the bars-only
    separator between a complete command and its first output row: whatever this returns True for,
    that output row is glued into the command instead. So each signal must be one that a COMPLETE
    command can never show.

      * the fragment ends on a shell continuation token (``&&``, ``||``, ``|``, ``\``);
      * a quote is still OPEN at the end of the fragment, or a parenthesis opened OUTSIDE any
        quote is still unclosed — the wrap cut the command mid-argument. Live at 122x43:
        ``python -c "import py_compile; py_compile.compile('petite_worm.py',`` /
        ``doraise=True); print('ok')"`` — the double quote is still open at the cut.

    Quote state is TRACKED, not counted, and parentheses are counted only outside quotes: a
    complete ``echo "("`` has a literal unmatched parenthesis and a complete ``echo "it's"`` has
    an odd number of apostrophes, and counting either would glue their output into the command
    (the AU's rework-#3 finding). A trailing comma is NOT a signal for the same reason —
    ``echo foo,`` is a complete command; the live wrap that ended in a comma is already caught by
    its open quote.
    """
    quote = ""      # "'" or '"' while inside one
    depth = 0       # parentheses opened OUTSIDE any quote
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            if ch == "\\" and quote == '"':
                i += 2                      # an escape only escapes inside double quotes
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "\\":
            i += 2                          # escaped character outside quotes
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    if quote or depth > 0:
        return True
    return bool(_CONTINUES_RE.search(cmd))

# Header verb -> canonical tool name
_VERB_TO_TOOL = {
    "Wrote": "Write",
    "Created": "Create",
    "Updated": "Update",
}


_CODE_LINE_RE = re.compile(r"^\d+(?:\s|$)")


def _strip_gutter(line: str):
    """Strip the ┃ gutter; return the content, or None if the line is chrome (no gutter).

    The bar is stripped WITHOUT its trailing spacing first, because that spacing is what tells the
    sidebar rule where the row's content actually starts. Eating it made a row holding ONLY the
    right-hand sidebar (``┃`` + 70 spaces + ``LSPs are disabled``) look like left-column content:
    live at 122x43 it became the STATUS of a `$ pwd && ls` row — a result the command never
    printed."""
    if "┃" not in line:
        return None
    m = _GUTTER_BAR_RE.match(line)
    if not m:
        return None
    return _strip_sidebar(line[m.end():]).strip()


#: A code-echo row opens with its LINE NUMBER; everything after it is the file's content.
_NUM_PREFIX_RE = re.compile(r"^(\d+)(\s.*)$")


def _strip_sidebar(text: str) -> str:
    """Drop opencode's right-hand STATUS SIDEBAR (``Context`` / ``12,805 tokens`` / ``1% used``
    / ``LSPs are disabled``), which it paints far to the right of the same rendered row.

    ONE implementation for the opencode lane: the chat parser's ``_strip_right_sidebar``, reused
    rather than re-written (two copies drift). Without it the sidebar text merges into whatever
    the row holds — live nro 6 stored a Bash target of ``ls /home/…/sandbox   Context 11,567
    tokens agy_engine_test … 1% used …``: a command that was never run.

    A NUMBERED row is measured AFTER its line number (see ``opencode_code_history._strip_sidebar``
    for the truncation that taught us this): a code line's own indentation is otherwise read as
    the gap before the sidebar."""
    lead = text[:len(text) - len(text.lstrip())]
    m = _NUM_PREFIX_RE.match(text.lstrip())
    if m:
        return (lead + m.group(1) + opencode_screen._strip_right_sidebar(m.group(2))).rstrip()
    return opencode_screen._strip_right_sidebar(text).rstrip()


def _content(line: str):
    """The line's content in EITHER of opencode's two renders of a tool block.

    The gutter is opencode's usual wrapper, but not a guarantee: on a narrower pane (the live
    validation run got 43x120 instead of the usual 300x300) it painted an entire write block —
    header and numbered body — with NO gutter at all. Requiring the gutter meant the only capture
    holding `# Wrote snake.py` was invisible here, and the turn's tool calls AND code changes were
    both recorded as nothing while the body leaked into chat.

    Returning the bare line is safe because recognition is anchored on the strict header regexes
    below (a known verb, or `$`/`←`), not on the gutter: ordinary prose matches none of them.
    """
    stripped = _strip_gutter(line)
    return stripped if stripped is not None else line.strip()


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each tool call visible in the screen lines, in order."""
    out: list = []
    pending = None
    status_open = False   # may the CURRENT pending Bash tool still adopt a status line?
    cmd_open = False      # is the pending Bash tool's COMMAND still being wrapped across rows?

    def _flush():
        nonlocal pending
        if pending:
            out.append(pending)
            pending = None

    for raw in lines or []:
        line = str(raw).rstrip()
        if not line.strip():
            # A BLANK row ends the tool's own block. Command output is rendered inside the same
            # contiguous `┃` run as its `$ <cmd>` header (a bars-only row may sit between them);
            # the next TURN is separated by a blank. Without this boundary a pending Bash tool
            # stayed status-hungry across turns and adopted the NEXT USER PROMPT as its output —
            # live run 13:15 recorded `python3 -m py_compile … && echo OK` with the status
            # "tell me a long story, several paragraphs". An empty status is honest; a status
            # made of the user's next question is a fabrication.
            status_open = False
            cmd_open = False
            continue
        content = _content(line)
        hm = _HEADER_RE.match(content)
        if hm:
            verb = hm.group(1)
            tool = _VERB_TO_TOOL.get(verb, verb)
            target = hm.group(2).strip()
            _flush()
            pending = {"tool": tool, "target": target, "status": ""}
            status_open = True
            cmd_open = False
            continue
        em = _ARROW_HEADER_RE.match(content)
        if em:
            verb = em.group(1)
            _flush()
            pending = {"tool": _VERB_TO_TOOL.get(verb, verb),
                       "target": em.group(2).strip(), "status": ""}
            status_open = True
            cmd_open = False
            continue
        sm = _SEARCH_ROW_RE.match(content)
        if sm:
            # A `✱ <Verb> <args> (<result>)` row is a COMPLETE call on one line: flush whatever
            # was pending and emit it settled. The trailing parenthesised result is the status;
            # a row still running carries none and settles on a later sweep (the store's job).
            _flush()
            rest = sm.group(2).strip()
            rm = _SEARCH_RESULT_RE.match(rest)
            target, status = (rm.group(1).strip(), rm.group(2).strip()) if rm else (rest, "")
            out.append({"tool": sm.group(1), "target": target, "status": status[:120]})
            status_open = False
            cmd_open = False
            continue
        bm = _BASH_HEADER_RE.match(content)
        if bm:
            _flush()
            pending = {"tool": "Bash", "target": bm.group(1).strip(), "status": ""}
            status_open = True
            cmd_open = True
            continue
        # A WRAPPED command line. opencode word-wraps a long `$ <cmd>` at the box width and
        # renders the remainder on the very next row — live nro 6 at 122 cols:
        # `$ rm …/_tool_test_marker.txt &&` + `echo "OK: removed"`, stored as a TRUNCATED target
        # whose status was the rest of its own command (a command that never ran in that form,
        # and a result that was never printed).
        #
        # The join is admitted ONLY when the stored fragment is SYNTACTICALLY INCOMPLETE — it
        # ends on a shell continuation token. Anything else adjacent to the header is treated as
        # output, because the separator rule is not reliable: the SAME `ls` command rendered with
        # its bars-only separator on one sweep and without it on the next, and the permissive
        # version glued the directory listing (and the right-hand sidebar) into the command
        # (live 06:26:18, this run). A truncated target is honest; an invented one is not.
        if pending and cmd_open and pending["tool"] == "Bash" and _strip_gutter(line) is not None:
            s = content.strip()
            if s and _incomplete(pending["target"]):
                pending["target"] = f"{pending['target']} {s}".strip()
                continue
            cmd_open = False          # complete command (or a bars-only row): output follows
        # Status of a pending Bash tool: the next non-empty content line (the command's output).
        # Restricted to a GUTTERED line: without the gutter this line is only known to follow the
        # command on screen, which in the gutterless render can just as easily be the model's own
        # prose. A missing status is honest; an invented one is not. (Header recognition above
        # stays gutter-agnostic — that is where the real loss was.)
        if (pending and status_open and pending["tool"] == "Bash" and not pending["status"]
                and _strip_gutter(line) is not None):
            s = content.strip()
            if s:
                # Truncate, THEN strip again: the cut can land inside the screen-pad whitespace a
                # repaint leaves between the result and a trailing artifact, and a status that
                # differs from the previous sweep's only by that pad is a NEW digest in the
                # tool-call store — the §4c status-growth duplicate. Normalising here means a
                # pure-whitespace repaint never even reaches the store.
                pending["status"] = s[:120].rstrip()
    _flush()
    return out
