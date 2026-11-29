"""Extract Hermes (MiniMax-M3) TOOL CALLS from the terminal screen render (independent — no db).

Hermes paints tool activity in a ``┊`` (U+250A) gutter and file changes as raw unified diffs. We
recognise three sources of tool calls on screen:

  * **Write / Edit** — a unified-diff block ``a/<path> → b/<path>`` + hunk header
    ``@@ -A,B +C,D @@`` + a few ``+``/``-``/space content lines. Tool name is decided by the first
    hunk: ``@@ -0,0 +…`` -> **Write** (new file), anything else -> **Edit**.
  * **Bash** — a gutter line of the form ``┊ <glyph> $ <command>  <N.N>s``. The trailing timing
    (e.g. ``  0.1s``) and an optional ``[result…]`` tail are split off; the command is kept whole
    (``&&``, quoted strings, ``cd …``, etc.) and the ``[…]`` tail becomes the row's status.
  * **NAMED TOOLS** — every other MiniMax-M3 tool renders in one uniform shape with NO ``$``::

        ┊ 🔍 fetch     example.com     0.0s   [DuckDuckGo (ddgs) is a search-only backend an...]
        ┊ ⟲ recall    ""              0.1s
        ┊ 📚 skills    list all        0.1s
        ┊ 🧠 memory    +memory: "…"    0.0s   [full]
        ┊ ⚙ proc      ls processes    0.0s

    i.e. ``┊ <glyph> <toolname> <args…>  <N.N>s [optional result…]`` -> ``{tool: <toolname>,
    target: <args>, status: <the […] result>}``. Before this the ``$``-anchored Bash rule was the
    only gutter rule, so the WHOLE named-tool family dropped and a hermes session full of tool
    calls stored zero rows for them (card §4c; re-proved live 2026-07-26 — a sweep that displayed
    16 settled calls stored 6 rows, the 4 Bash lines and the 2 diff-derived Edits, and not one of
    the 10 named-tool calls).

Several lines that LOOK like tools are NOT emitted:

  * ``┊ ✍``                          — appears TWICE per write (so it would double-count)
  * ``┊ <glyph> preparing <x>…``      — the RUNNING frame of a named tool; only the settled line
    (the one carrying ``<N.N>s``) is stored, so no running→settled pair has to be collapsed
  * ``┊ 🔧 patch <path>  <t>``        — redundant; the Edit comes from the diff block
  * ``┊ ✍️ write <path>  <t>``        — likewise redundant; live 2026-07-26 one write_file painted
    BOTH this line and its ``a/worm.py → b/worm.py`` diff, so emitting it would double-count
  * ``┊ review diff``                 — human-side review step
  * ``┊ 💻 preparing terminal…``      — redundant; the Bash that runs the command is the real tool
  * anything inside the ``╭─ ⚕ Hermes ─╮ … ╰─╯`` box — that's prose, not a tool

A ``┊ <glyph> $ …`` line stays **Bash** (the ``$`` guard wins over the named-tool rule — there is
no tool named ``$``), and the diff block stays the record for file mutations.

REPEAT INVOCATIONS: hermes runs the same call again and again and renders every one of them
identically, which the shared store's content digest reads as one call. Each repeat therefore
carries an ``occurrence`` ordinal — see ``_number_occurrences`` below and ``OCCURRENCE ORDINALS``
in ``tool_calls/store.py``.

Best-effort by nature (the terminal shows summaries, not structured args); the durable record is
what the CLI printed.
"""
from __future__ import annotations

import re
from typing import List

from observatory.hermes_code_history import (_DIFF_HEADER_RE, _HUNK_RE, _is_frame_chrome,
                                             unglue_gutter)

# Bash shell line: ┊ <glyph> $ <command>  <N.N>s
_BASH_RE = re.compile(r"^\s*┊\s+\S+\s+\$\s+(.+?)\s*$")

# Trailing timing on a bash command: whitespace + <digits>[.<digits>]s + end
_TIMING_TAIL_RE = re.compile(r"\s+\d+(?:\.\d+)?s\s*$")

# The row's tail: the run time, then optionally the result the CLI appends after it
# ("  60.1s   [BLOCKED: User denied this command…]"). The result may be CUT OFF mid-bracket when
# it is a multi-line value — live 2026-07-26 an execute_code row ended
# "…retry  0.1s [Traceback (most recent call last):" with the ``]`` two rows further down, and a
# closed-bracket rule dropped that whole call. So the bracket is opened, never required to close;
# the TIMING is what proves a tail is a tail, which keeps a command that merely ends in "[…]" whole.
_ROW_TAIL_RE = re.compile(r"^(.*?)\s+\d+(?:\.\d+)?s(?:\s+(\[.*))?\s*$")

# Named tool line: ┊ <glyph> <name> <args…>  <N.N>s [optional result…]
_NAMED_TOOL_RE = re.compile(
    r"^\s*┊\s+\S+\s+([A-Za-z_][\w.\-]*)\s*(.*)\s+\d+(?:\.\d+)?s(?:\s+(\[.*))?\s*$"
)

#: Gutter names that must NOT become a row of their own — each is already recorded by another
#: source (see the module docstring's drop-list). ``preparing`` is the running frame.
_DROP_TOOLS = {"preparing", "patch", "write", "review"}


def _split_tail(text: str):
    """Return ``(command, status)``: the trailing ``[result…]`` and the ``N.Ns`` timing removed."""
    m = _ROW_TAIL_RE.match(text)
    if not m:
        return _TIMING_TAIL_RE.sub("", text).rstrip(), ""
    return m.group(1).rstrip(), (m.group(2) or "").strip()


def _is_diff_content(line: str) -> bool:
    """Return True if ``line`` is a +/space/- body line of a unified diff (not a hunk header)."""
    if not line:
        return False
    # A gutter row (bash or chrome activity marker) is never diff content — but a diff line may
    # carry a ``┊`` as CONTENT, so the test is LEADING-only (AU rework #2); a glued gutter row was
    # already re-anchored by ``unglue_gutter`` before this runs.
    if line.lstrip().startswith("┊"):
        return False
    return line[0] in ("+", "-", " ")


def extract_tool_calls(lines: List[str]) -> list:
    """Return [{tool, target, status}] for each tool call visible in the screen lines, in order."""
    # A repaint can glue the input hint bar in front of a gutter row (the observatory's 300x300
    # SPAWN geometry does it to every tool line — see ``unglue_gutter``); re-anchor those first,
    # or every ``^┊`` rule below misses the call.
    rows = [unglue_gutter(str(l).rstrip()) for l in (lines or [])]
    out: list = []
    # Pending Write/Edit waiting for its tool-name to be decided at the first hunk
    pending_diff = None  # {"target": b-path, "tool": None|"Write"|"Edit"}

    def flush():
        nonlocal pending_diff
        if pending_diff is not None:
            out.append({
                "tool": pending_diff["tool"] or "Edit",
                "target": pending_diff["target"],
                "status": "",
            })
            pending_diff = None

    for line in rows:
        # Bash shell line: emit a Bash tool
        mb = _BASH_RE.match(line)
        if mb:
            flush()
            cmd, status = _split_tail(mb.group(1))
            out.append({"tool": "Bash", "target": cmd, "status": status})
            continue

        # Named tool line (no `$`): ┊ <glyph> <name> <args…>  <N.N>s [result…]
        mn = _NAMED_TOOL_RE.match(line)
        if mn and mn.group(1).lower() not in _DROP_TOOLS:
            flush()
            out.append({
                "tool": mn.group(1),
                "target": (mn.group(2) or "").strip(),
                "status": (mn.group(3) or "").strip(),
            })
            continue
        if mn:
            flush()      # a dropped gutter name still ends any pending diff block
            continue

        # Diff header: start a pending Write/Edit (tool decided at the first hunk)
        md = _DIFF_HEADER_RE.match(line)
        if md:
            flush()
            pending_diff = {"target": md.group(2), "tool": None}
            continue

        # Hunk header: if we're inside a pending diff, decide Write/Edit
        mh = _HUNK_RE.match(line)
        if mh and pending_diff is not None and pending_diff["tool"] is None:
            oldstart = mh.group(1)
            oldcount = mh.group(2)  # may be None
            pending_diff["tool"] = "Write" if (oldstart == "0" and oldcount == "0") else "Edit"
            continue

        # In a pending diff: keep diff-content lines, otherwise flush. On the strip feed the
        # sweep reads (runtime/loops.py), hermes redraws its footer between every diff row, so a
        # repaint frame must NOT end the block — otherwise the ``@@`` hunk never reaches the
        # Write/Edit decision above and every new file is stored as an "Edit".
        if pending_diff is not None:
            if _is_frame_chrome(line) or _is_diff_content(line):
                continue
            flush()
            continue

        # Chrome / prose / rule: ignore (no pending, not a tool)

    # A diff block still open at the END of the capture is being PAINTED (hermes draws it one row
    # per repaint frame). Its Write/Edit name is decided by the first hunk, which may not have been
    # painted yet — emitting now would file the row under the wrong tool and the finished block
    # would add a second one. The next sweep sees the whole block; drop the pending one.
    pending_diff = None
    return _number_occurrences(out)


def _number_occurrences(calls: list) -> list:
    """Tag each REPEAT of an identical ``(tool, target, status)`` with its occurrence number.

    Hermes runs the same call again and again — three genuine ``echo probe`` shells, three
    ``skill python-curses-tui`` lookups — and the pane renders every one of them identically once
    the run time is stripped. The shared store dedups on ``_digest(tool, target, status)`` held as
    a FULL-history set (the defence against repaint TUIs re-presenting their whole tail every
    sweep), so all three collapsed into ONE row: live 2026-07-26 pane 7b84503383db displayed three
    settled ``┊ 💻 $ echo probe`` lines and the store held one; run 2026-07-26_0003 saw the same
    with three ``skill`` invocations (final_pane_strip.txt:2140/2216/2227 → one row).

    The 2nd, 3rd, … identical call therefore carries ``occurrence: 2|3|…``, which
    ``tool_calls.store._digest`` folds into the hash — three genuine calls, three digests, three
    rows. The FIRST occurrence carries NO field, so its digest, and every other extractor's
    (none of them emit this key), is byte-identical to before.

    Why this is a count and not a fabricated id: the number is not invented data about the call,
    it is *how many times this capture showed it* — and it is stable, because hermes' feed is the
    append-only PTY strip. Re-parsing the same strip next sweep numbers the same rows the same way,
    so a repaint re-presentation still lands on a digest the store has already seen and is still
    skipped. A window that has slid past the earliest occurrence renumbers DOWNWARD, which can only
    match an already-stored digest — it can never manufacture a new row. Verified live: a resize to
    90x24 and back (a full TUI redraw) left the three ``echo probe`` rows at exactly three
    occurrences in the strip."""
    counts: dict = {}
    for call in calls:
        key = (call.get("tool"), call.get("target"), call.get("status"))
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > 1:
            call["occurrence"] = counts[key]
    return calls
