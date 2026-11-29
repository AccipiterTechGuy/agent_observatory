"""The chain-integrity / clean-split stage — card section 4, acceptance item 3.

WHAT THE CARD ASKS FOR. "After capture and before durable stores, one chain-integrity stage owns
continuity and routing", with five owners and one rule: ``user``, ``assistant``, ``tool``,
``code``, ``unknown``, and **one output span may have at most one owner**. The conversation stream
carries only true user and assistant turns; tool and code material stays in the stores that own
it; ambiguous material is *quarantined for diagnostics, never guessed into conversation*.

WHY THIS EXISTS AS A MODULE, and it is not a refactor. Until now the split was enforced only by a
CHECK — the corpus rig's stream-ownership canary — and the product had no routing step at all. The
consequences were measured, not theorised:

  * Three CLIs put rendered tool and code rows straight into the conversation: qwen 34, hermes 30,
    claude 7 (at production scrollback, qwen 66 and kimi 12). Those were pinned as an open defect
    in ``STREAM_OWNERSHIP_OPEN`` rather than fixed, because the fix is this seam.
  * ``unknown`` had no route in the product AT ALL — no role, no destination, nothing in
    ``chat_history/``, ``tool_calls/`` or ``code_history/``. Invariant 8 was unprovable because
    the thing it describes did not exist. (The consumer's ``_record_quarantine`` is the INPUT
    side: it quarantines ledger events by provenance, which is a different question.)

WHERE IT RUNS. ``store.append_assistant_message``, which every writer of an assistant turn passes
through — the sweep, the assistant-only lane and all nine per-CLI store modules, since the fork to
``write_turn`` happens inside it. Routing before the dedup gates is deliberate: the hash and
fragment gates then compare PROSE against prose, so a reply whose only change between two captures
is a tool row no longer reads as a new turn.

THE DETECTOR IS SHARED WITH THE CANARY, in this direction: ``scripts/cli_shape_rig.py`` imports
``is_tool_or_code_row`` from here. It used to define its own, and a check that defines its own copy
of the thing it is checking measures the copy. The rules and both grading panels (60 real tool
shapes, 46 prose lines that name a tool/command/file, 7 markdown bullets — ``tests/
test_tool_row_detector.py``) came from that canary and keep their history:

  1. ROWS ARE FOLDED, so nothing may anchor at ``^``. Several parsers join consecutive screen rows
     into one paragraph, gluing the previous row's last column onto the next row's first — for
     qwen that column is the pane's right-edge scrollbar (U+2588/U+2502 at column 122). Every rule
     uses ``search`` and anchors on ``_EDGE``: line start OR a gutter/scrollbar/box glyph.
  2. PROSE MUST NOT MATCH. Leakage is a tool ROW in the conversation, not the model MENTIONING the
     file it wrote. "I created snake_zq.py" is ordinary prose and belongs in the chat.

TWO THINGS THIS STAGE ADDS THAT THE CANARY DID NOT HAVE.

  FENCES. A row inside a ``` fence in the model's own message is the ASSISTANT's — the model
  writing a diff into a code block is answering, not invoking a tool. The canary read the durable
  body row by row with no fence state, which was harmless for a check that only counted, and would
  be a content-destroying bug in a router. Rows inside a fence are assistant-owned, always.

  AMBIGUITY IS A CATEGORY. When rules of two different owners claim the same row, the card's "at
  most one owner" is violated by construction, so the row is ``unknown``: kept out of the
  conversation AND out of both stores, recorded with the rules that fought over it. That is the
  first real ``unknown`` route in the product. Its record is bounded per chat AND across chats
  (``quarantine_report``), and since 2026-08-06 it is durable: one file per chat, so a span routed
  before an observatory restart is still answerable after it. What remains of 4.2 here is the
  output-chain linkage, not the record.
"""
from __future__ import annotations

import logging
import re
from collections import OrderedDict
from dataclasses import dataclass

log = logging.getLogger(__name__)

#: The five owners. ``user`` is produced by the input chain (the ledger consumer and the sweep's
#: user lane); this module routes OUTPUT, so it assigns the other four.
USER = "user"
ASSISTANT = "assistant"
TOOL = "tool"
CODE = "code"
UNKNOWN = "unknown"
OWNERS = (USER, ASSISTANT, TOOL, CODE, UNKNOWN)

_MARK = r"[●○◆•✓✔⊶✗✱⏺]"                 # call/result status glyphs, all eight CLIs
_EDGE_CHARS = "│┃┊█▌▐❙⎿└╰╭"             # pane furniture: gutters, box sides, the scrollbar column
_EDGE = r"(?:^|[" + _EDGE_CHARS + r"])"  # line start OR the fold boundary — never bare ^
_TOOL_NAME = (r"(?:Bash|Shell|Run|Read|Edit|Write|WriteFile|ReadFile|MultiEdit|NotebookEdit"
              r"|Create|Update|Delete|Patch|List|Ls|Glob|Grep|Search|Fetch|WebSearch|WebFetch"
              r"|Task|Agent|TodoWrite|TaskList|TodoList|Terminal|Command)")
_SHELLY = r"(?:Shell|Bash|Run|Terminal|Command|Exec)"

#: A FILE-SHAPED TOKEN: carries a slash, or a dotted name whose extension STARTS WITH A LETTER.
#: The letter is the whole point — `\S+\.\w{1,6}` also matches `3.5` and `1.2`, so "the ratio was
#: 3.5 (+12 -3)" would be read as a path plus a tally and the sentence deleted.
_PATH_TOKEN = r"(?:\S*/\S*|\S+\.[A-Za-z]\w{0,5})"

#: WHAT MAY FOLLOW A TOOL ROW'S TARGET. This is the discriminator between a tool call row and a
#: bulleted sentence that happens to name a tool and a file, and it exists because BOTH mistakes
#: are real and both were made here in consecutive commits:
#:
#:   * with no terminator at all, `● Read docs/guide.md for the rest` was routed away — the
#:     model's answer, deleted;
#:   * with "ends at the target" as the only terminator, seven ordinary tool shapes leaked back
#:     into the conversation: `- 42 lines`, `: added the flag`, `, snake_v2.py`, `-> ok`, `...`,
#:     `done`, `ok`.
#:
#: The rule the two panels agreed on: a tool row continues with ANNOTATION, prose continues with a
#: SENTENCE. Annotation is punctuation-led (a dash, colon, comma, arrow, bracket, paren, tally, the
#: pane's own furniture), a truncation marker, a +N -N count, or a terminal status word. A sentence
#: starts with a word — "for the rest", "to add the flag" — and stays in the conversation.
#:
#: BOTH DIRECTIONS ARE GRADED, which is the part that matters more than the clause itself:
#: ``PROSE_THE_ROUTER_MUST_KEEP`` guards widening and ``TOOL_ROWS_THE_ROUTER_MUST_TAKE`` guards
#: narrowing (tests/test_chain_ownership.py). The census pin cannot see either — it counts CORPUS
#: rows, and the corpus is eight CLIs on one six-step protocol, so a shape it lacks is a shape it
#: cannot defend. What this rule still gets wrong is named in ``KNOWN_ROUTING_LIMITS``.
_STATUS_WORD = (r"(?:done|ok|okay|failed|fail|error|errors|success|succeeded|skipped|cancell?ed"
                r"|timed\s+out|no\s+changes|unchanged|created|updated|deleted)")
_TOOL_TAIL = (r"(?:\s*$"                                  # ends at its target
              r"|\s*[·(\[" + _EDGE_CHARS + r"]"           # tally, paren, bracket, pane furniture
              r"|\s*[-–—:;,>→»|]"                          # punctuation-led annotation
              r"|\s*(?:\.{3}|…)"                          # truncation, either spelling
              r"|\s+[+-]\d"                               # a +N -N count
              r"|\s+" + _STATUS_WORD + r"\b\s*$)")        # a terminal status word

#: A STRICTER TAIL, FOR ROWS WITH NO TOOL NAME IN THEM. `_TOOL_TAIL`'s punctuation clause admits a
#: comma or dash followed by ANYTHING, which is affordable for the tool-name arm because a listed
#: `_TOOL_NAME` is doing the identifying: `● Edit src/main.py: added the flag` is a tool row and
#: `● Edit src/main.py: the flag lives there` is prose, and no tail rule tells those apart — the
#: capitalised tool name is the whole signal, which is why that arm keeps the loose tail and why
#: tightening it globally would fail three rows pinned in ``TOOL_ROWS_THE_ROUTER_MUST_TAKE``.
#:
#: THE TALLY ARM HAS NO SUCH ANCHOR — it is a glyph, a path and a count — and `_MARK` contains `•`,
#: which is also the markdown bullet. So with the loose tail a model's own changelog was routed
#: away: `• updated snake_zq.py (+12 -3), which fixed the flicker` classified CODE, and a four-line
#: answer came back with both of its bullets deleted. The same file already keeps
#: `• Edit src/main.py to add the flag` as prose; the only difference was a tally.
#:
#: So here annotation must be annotation, and EVERY CLAUSE MUST END THE ROW. The first version of
#: this tail applied "punctuation followed by a sentence is a sentence" to `-–—:;,` and exempted
#: `(`, `[` and the truncation marker, which left three clauses deleting prose:
#:     `• updated snake_zq.py (+12 -3) (mostly whitespace)`      the paren opener, 5 shapes
#:     `• I rewrote snake_zq.py (+40 -12)... still tidying up`   the truncation opener, 2 shapes
#:     `• the tests for snake_zq.py (+2 -0) failed`              a status word that is also English
#: A parenthetical after a diffstat is the most natural thing to write after a diffstat. So the
#: bracket openers are gone entirely — a trailing `(…)` is prose — and truncation must be the last
#: thing on the row.
#:
#: NAMED CLAUSES, not an inline alternation, because the tail is what four consecutive audits have
#: found holes in and each hole was a clause the panels never exercised in the DELETE direction.
#: ``test_every_tally_tail_clause_is_graded_in_BOTH_directions`` enumerates this tuple and demands
#: a tool row AND a prose row per clause, so a new clause arrives with its own two rows or the
#: suite fails.
_TALLY_TAIL_CLAUSES = (
    ("ends the row", r"[\s" + _EDGE_CHARS + r"]*$"),
    # The middle dot is a vendor separator, not prose punctuation — codex writes `· 2 files`. It is
    # the one opener that may carry content, and it is here on that basis alone.
    ("middot separator", r"\s*·[^\n]*$"),
    ("truncation ending the row", r"\s*(?:\.{3}|…)[\s" + _EDGE_CHARS + r"]*$"),
    ("terminal status word", r"\s*[-–—:;,]?\s*" + _STATUS_WORD + r"\b[\s" + _EDGE_CHARS + r"]*$"),
)
_TALLY_TAIL = r"(?:" + r"|".join(p for _n, p in _TALLY_TAIL_CLAUSES) + r")"

#: WHAT MAY SIT BETWEEN THE GLYPH AND THE PATH on the tally arm: ONE capitalised word. Not zero.
#:
#: The tail cannot finish this job and four passes of tightening it were four passes of proving so.
#: `• Edited snake_zq.py (+1 -1) ok` and `• the tests for snake_zq.py (+2 -0) failed` have the same
#: tail; what differs is the head. A tool row is a template — glyph, VERB, target, count — and a
#: bulleted sentence is a sentence. Every prose shape an audit has supplied has either a lowercase
#: head (`updated`, `see`, `rewrote`, `trimmed`, `fixed`) or more than one word (`I left the layout
#: in`, `the tests for`).
#:
#: THE WORD WAS OPTIONAL FOR ONE COMMIT AND THAT DELETED A CHANGELOG. `\s*(?:[A-Z]\w*\s+)?` claims
#: `• snake_zq.py (+12 -3)` — the terse file-plus-diffstat bullet, which is a canonical way for a
#: model to summarise its own work — and a four-line answer came back with both bullets gone. The
#: evidence was never there: of the corpus rows this arm can claim, SEVEN take the capitalised-word
#: branch (codex `• Edited snake_zq.py (+1 -1)`) and ZERO take the empty one. kimi's 16 go through
#: arm 2, which has no head. The template the clause was derived from always carries its verb.
#:
#: NAMED BRANCHES for the same reason the tail has named clauses, and because the commit that
#: introduced that standard did not apply it to the clause it was adding — which is how the empty
#: branch shipped unevidenced. ``test_every_tally_branch_is_graded_in_BOTH_directions`` walks the
#: head and the tail together.
_TALLY_HEAD_BRANCHES = (
    ("one capitalised word", r"\s*[A-Z]\w*\s+"),
)
_TALLY_HEAD = r"(?:" + r"|".join(p for _n, p in _TALLY_HEAD_BRANCHES) + r")"

#: The named parts of the tally arm, so one test can walk every branch of every part. A part that
#: grows a branch grows it with a tool row and a prose row or the suite fails.
_TALLY_PARTS = (("head", _TALLY_HEAD_BRANCHES), ("tail", _TALLY_TAIL_CLAUSES))


#: (owner, regex, what it covers). THE OWNER IS PART OF THE RULE, which is what makes "at most one
#: owner" checkable rather than aspirational: a row claimed by rules of two owners is ambiguous by
#: construction and becomes ``unknown``. The prose panel is what keeps this list honest — widening
#: any clause without re-running it is how the previous detector got to zero matches on 490 real
#: screens while 90 tool rows sat in the conversation.
_RULES = (
    (TOOL, re.compile(r"^\s*\[(?:tool|result):"), "the store's own tool/result echo"),
    (CODE, re.compile(r"(?:^|\s)(?:diff --git |@@[^@]{0,80}@@|--- a/|\+\+\+ b/)"), "diff furniture"),
    (CODE, re.compile(r"(?:^|\s)a/\S+\s*→\s*b/\S+"), "hermes rename header"),
    (CODE, re.compile(_EDGE + r"\s*\d{1,5}\s{0,4}[+-]\s"), "numbered diff row"),
    # hermes' unnumbered +/- diff body. The sign must be followed by CODE — either immediately
    # (`+import curses`) or across an indent of FOUR or more (`+    direction = (1, 0)`). Narrow
    # spacing is the MARKDOWN BULLET form and is excluded, and the width is measured rather than
    # chosen: across all 1297 matching hermes rows the spaces after the sign are 0 (135), 4 (307),
    # 8 (486), 12 (171), 13 (66) and 16 (132) — NOT ONE row carries 1, 2 or 3, so `{4,}` keeps
    # every genuine diff row and costs nothing.
    #
    # IT WAS `{2,}` FOR ONE COMMIT AND THAT WAS A CONTENT-DESTROYING BUG. An audit drove the real
    # store and read back off disk: a model answering "-  install the dependency with pip" /
    # "-  run python3 snake_zq.py" / "-  press q to quit" lost all three lines from the durable
    # conversation, and an all-bullet answer returned skipped="routed" and never landed at all.
    # The version of this comment that shipped with `{2,}` already carried the argument against
    # it — "a CLI answering with a top-level bullet list would have failed a REQUIRED check" — and
    # then set the bound one space too tight anyway. Two-space bullets are the common markdown
    # style; the only reason no corpus caught it is that no corpus CLI happens to answer that way.
    (CODE, re.compile(r"^[-+](?:(?=[A-Za-z_@#\"'(){}\[\]])|(?=[ \t]{4,}\S))"), "bare +/- diff body"),
    # THE TALLY IS NOT THE SIGNAL. WHAT IT IS ATTACHED TO IS.
    #
    # This rule has now been wrong in both directions, one commit apart, and both were content
    # defects rather than style:
    #
    #   * UNANCHORED, `\(\+\d+\s+-\d+\)` matched anywhere in a line, so "I reviewed it and the
    #     change is (+12 -3), which looked right to me." was routed CODE and DELETED —
    #     `route_output` returned an empty conversation for it.
    #   * ANCHORED TO END-OF-ROW, the fix for that was wrong on BOTH sides of its own boundary.
    #     Prose whose last token is the tally was still deleted ("Overall the diff came to
    #     (+12 -3)"), and a genuine tool row carrying any annotation after the tally
    #     (`• Edited snake_zq.py (+1 -1) · 2 files`, `… — done`, `… …`, `… ok`) was claimed by NO
    #     rule and left in the conversation — with `_TOOL_TAIL` sitting thirty lines above,
    #     defined for exactly that question.
    #
    # So the discriminator is not where the tally sits in the row. It is WHAT PRECEDES IT: a tool
    # row attaches a tally to a PATH, and prose attaches it to a sentence. What FOLLOWS is
    # `_TOOL_TAIL`, the same annotation-versus-sentence rule both panels already agree on.
    #
    #   arm 1  <glyph> … <path> (+N -M) <annotation>     codex `• Edited snake_zq.py (+1 -1)`
    #   arm 2  <edge> +N -M <path> <annotation>          kimi  `   +1 -1 snake_zq.py`
    #
    # THE GLYPH IS REQUIRED ON ARM 1 AND THE PATH ON BOTH, and each carries its own case. Without
    # the glyph, "see config.yaml (+2 -0)" and "I edited snake_zq.py (+1 -1)" are deleted; without
    # the path, "• the net change is (+12 -3)" is — a markdown bullet, which is the `{2,}` bug's
    # family. `_PATH_TOKEN` demands an alphabetic extension so that "the ratio was 3.5 (+12 -3)"
    # is not read as a filename.
    #
    # MEASURED 2026-08-06: all 23 tally rows in the eight packed corpora kept, 0 lost, and 20 prose
    # shapes rejected — including the five an audit deleted through the router, and the five that
    # sit ON this rule's own boundary. What the corpus cannot show is a vendor that renders an
    # un-glyphed tally row; that is a leak, not a deletion, and it is the direction this module
    # chooses when it has to choose.
    (CODE, re.compile(_MARK + _TALLY_HEAD + _PATH_TOKEN + r"\s*\(\+\d+\s+-\d+\)" + _TALLY_TAIL
                      + r"|" + _EDGE + r"\s*\+\d+\s+-\d+\s+" + _PATH_TOKEN + _TALLY_TAIL),
     "(+1 -1) tally"),
    (TOOL, re.compile(_EDGE + r"\s*" + _MARK + r"\s*[A-Z][A-Za-z0-9_]*\("), "● Write(…) call"),
    # A tool row ends at its target or continues with ANNOTATION — see ``_TOOL_TAIL`` for the
    # discriminator and for the two opposite mistakes that produced it. All 17 rows this arm
    # matches in the corpus (grok `◆ Edit snake_zq.py`, `◆ List .  [hooks: 2]`, qwen
    # `✓ Read snake_zq.py`) are still routed, independently re-measured across all 20,428 rows.
    #
    # THE PANE EDGE IS A TERMINATOR, and leaving it out cost eight real qwen rows on the first
    # attempt — caught by the census pin, not by reasoning. qwen pads its rows to the pane width
    # and ends them with the right-edge scrollbar column, so `✓ Read snake_zq.py` arrives with a
    # hundred spaces and a `│` or `█` after the filename. "Ends at the target" has to mean "ends
    # at the target as the PANE renders it", which is the same fold/furniture fact rule 1 is about.
    #
    # WHAT STAYS AMBIGUOUS, named rather than glossed: a bullet whose whole content is
    # "<glyph> <Tool> <path>" — `• Edit src/main.py` with nothing after it — is indistinguishable
    # from a tool row by shape alone, and is routed as one. See ``KNOWN_ROUTING_LIMITS``.
    (TOOL, re.compile(_EDGE + r"\s*" + _MARK + r"\s+" + _TOOL_NAME + r"\b\s+(?=\S*[./])\S+"
                      + _TOOL_TAIL),
     "glyph + tool name + a path-shaped target"),
    (TOOL, re.compile(_EDGE + r"\s*" + _MARK + r"\s+" + _SHELLY + r"\b\s+\S"), "glyph + shell cmd"),
    (TOOL, re.compile(_EDGE + r"\s*x\s+[A-Z][A-Za-z0-9_]*\s+\{\""), "qwen rejected call"),
    (TOOL, re.compile(_EDGE + r"\s*" + _MARK + r"?\s*(?:Used|Using)\s+[A-Z][A-Za-z0-9_]*\s*(?:\(|·|$)"),
     "Used <Tool>(…)"),
    (TOOL, re.compile(r"(?:^|" + _MARK + r")\s*(?:Ran|Running)\s+(?:a command|\d+\s+)"), "Ran a command"),
    (TOOL, re.compile(_EDGE + r"\s*" + _MARK + r"\s*Ran\s+\S"), "glyph + Ran"),
    (TOOL, re.compile(r"(?:^|" + _MARK + r")\s*(?:Listed|Read|Wrote)\s+\d+\s+"
                      r"(?:director(?:y|ies)|files?|lines?|matches?)\b"), "Wrote N lines"),
    (TOOL, re.compile(_EDGE + r"\s*[←→]\s+" + _TOOL_NAME + r"\b"), "opencode ← Edit"),
    (TOOL, re.compile(_MARK + r"\s+\S[^\n]*\[hooks:\s*\d+\]"), "grok hooks tally"),
    (TOOL, re.compile(r"\b(?:pre_tool_use|post_tool_use|user_prompt_submit|session_start)\b"),
     "hook event name"),
    (TOOL, re.compile(r"┊\s+\S"), "hermes result gutter"),
    (TOOL, re.compile(_EDGE + r"\s*\$\s+\S"), "shell echo"),
    (TOOL, re.compile(r"(?:^|\s)[⎿└]\s+\S"), "result gutter"),
    (TOOL, re.compile(_EDGE + r"\s*\((?:no output|empty)\)"), "empty result"),
    (TOOL, re.compile(r"^\s*Command executed successfully\."), "result line"),
    (TOOL, re.compile(r"…\s*\+\d+\s+lines?\b|\(\d+ more lines,|\(ctrl\+o to expand\)"), "fold marker"),
    (CODE, re.compile(_EDGE + r"\s*\d{1,4}\s{2,}\S"), "numbered file listing"),
)

#: Fence delimiters, matched on the STRIPPED row. Both the backtick and tilde forms, because a
#: model that is showing markdown itself uses the other one.
_FENCE_RE = re.compile(r"^(?:`{3,}|~{3,})")

#: Per-chat quarantine, bounded. A diagnostic record must not become the thing that fills the disk.
_QUARANTINE_CAP = 200
_QUARANTINE: "OrderedDict[str, list]" = OrderedDict()
_QUARANTINE_CHATS = 64

#: AND DURABLE, which the in-memory version was not. Invariant 8's row said so in as many words —
#: "the record is in memory, not durable" — and an in-memory diagnostic is a diagnostic that is
#: gone by the time somebody asks: the observatory restarts (this run restarted it deliberately to
#: load a store change), and a routed span from before the restart is unanswerable. "Where did
#: that paragraph go" was the question this record exists for, and the process it lived in is the
#: one least likely to still be running when it is asked.
#:
#: Same shape as the ledger consumer's own quarantine — one JSON file per chat under the chat
#: history root, written atomically through the store's primitive — so there is one persistence
#: mechanism in this package rather than two.
_ROUTING_DIR = "_chain_routing"

#: AND BOUNDED ACROSS CHATS, on disk, which making the record durable had quietly stopped being
#: true. The in-memory dict evicts at ``_QUARANTINE_CHATS``; the files it wrote did not, so a
#: long-lived observatory accumulated one per chat forever — an audit measured 192 chats: 64 in
#: memory, 192 on disk, nothing reclaimed. The docstring had claimed "bounded per chat AND across
#: chats" since it was written, and durability made half of that false.
#:
#: WHY THE PRUNE IS DIRECTORY-DRIVEN AND NOT AN UNLINK WHEN THE DICT EVICTS, which is the obvious
#: fix and does not work: the dict is EMPTY after a restart, and files written by a previous
#: process are exactly what accumulates — nothing will ever pop their keys, so nothing would ever
#: unlink them. Reclamation has to be driven by the directory, which is the thing that persists,
#: rather than by the memory, which is the thing that does not.
#:
#: Same number as the memory bound so there is one, and the ceiling is stated rather than implied:
#: ``_QUARANTINE_CAP`` records of at most 400 chars is roughly 90 KB for a maximally busy chat, so
#: 64 of them is under 6 MB — a diagnostic surface, not a store.
_ROUTING_KEEP = _QUARANTINE_CHATS

#: Reclaim orphans once per process even when no new chat file is created: after a restart every
#: write may land on an existing file, and the leftovers from the process before would never be
#: looked at. One scandir per process is the price of that case.
_pruned_this_process = False


#: WHAT THIS STAGE KNOWINGLY GETS WRONG. Named here because an audit asked for exactly that —
#: "name it, do not necessarily fix it" — and because an implicit limit in a router is the shape
#: this card keeps paying for. Each entry is executed by ``tests/test_chain_ownership.py``, so a
#: limit that quietly changes behaviour fails rather than drifting into folklore.
KNOWN_ROUTING_LIMITS = {
    "unclosed_fence_passes_everything_after_it":
        "A capture truncated mid-fence leaves every following row assistant-owned, so tool rows "
        "after an unopened/unclosed ``` stay in the conversation. This is a LIVE BYPASS of a "
        "non-waivable check and it is deliberate: the alternative is deleting the model's answer "
        "on a truncated frame, and a leak is visible in the transcript and recoverable while a "
        "deletion is neither. Cost is bounded by how often a capture ends mid-fence.",
    "a_markdown_bullet_indented_four_or_more_is_read_as_a_diff_body":
        "`-    a four-space aligned bullet` is routed as CODE and leaves the conversation. This "
        "is the boundary the measurement chose rather than an oversight: hermes' real diff body "
        "starts at exactly 4 spaces (0, 4, 8, 12, 13, 16 across all 1297 rows, never 1-3), so any "
        "bound that keeps those rows must take 4-space bullets with them. Bullets at 1-3 spaces — "
        "the ordinary markdown styles — are safe. The residue is a deliberately-aligned bullet "
        "list, and it is the same trade as the entry below: a leak is visible and recoverable, a "
        "deletion is not, so the bound sits where it costs the fewest real answers.",
    "a_bare_bullet_naming_a_tool_and_a_path_is_read_as_a_tool_row":
        "`• Edit src/main.py` with nothing after it is indistinguishable BY SHAPE from a tool "
        "call row, and is routed as one. A bullet that keeps talking (`• Edit src/main.py to add "
        "the flag`) is prose and is kept — see ``_TOOL_TAIL`` for the annotation-versus-sentence "
        "discriminator. The residue is a bullet that says nothing but a tool name and a path.",
    "the_tool_name_arms_tail_admits_a_sentence_after_punctuation":
        "OPEN DEFECT, not a trade — `● Read docs/guide.md, which explains the rest` and `● Edit "
        "src/main.py, the flag lives there` are routed TOOL and leave the conversation. This is "
        "live model-prose deletion. ``_TOOL_TAIL``'s punctuation clause admits a comma or dash "
        "followed by ANYTHING, which is what the tally arm's tail did for four passes before it "
        "got ``_TALLY_TAIL``. The reason it is recorded rather than fixed is that the same clause "
        "carries three rows pinned in ``TOOL_ROWS_THE_ROUTER_MUST_TAKE`` — `● Read src/main.py - "
        "42 lines`, `● Edit src/main.py: added the flag`, `● Read snake_zq.py, snake_v2.py` — and "
        "`: added the flag` versus `: the flag lives there` cannot be separated by shape. Fixing "
        "it needs the same head-shaped move the tally arm took, and it is ranked BELOW the two "
        "recorded product leaks (qwen's tool result and claude's `rm -rf` in the durable "
        "conversation), which are seven passes old and are the actual Phase 4.1 item.",
}


@dataclass(frozen=True)
class Span:
    """One contiguous run of rows with exactly one owner, and the rule that claimed it."""

    owner: str
    text: str
    reason: str = ""

    @property
    def rows(self) -> int:
        return len(self.text.splitlines())


@dataclass(frozen=True)
class Routed:
    """The result of routing one output block: what the conversation keeps, and where the rest
    went. ``counts`` is per owner, in ROWS, because that is the unit the canary measures and the
    unit an operator can check against a screen."""

    conversation: str
    spans: tuple
    counts: dict

    @property
    def routed_away(self) -> int:
        return sum(n for owner, n in self.counts.items() if owner != ASSISTANT)


def classify_row(line: str) -> str:
    """The owner of ONE row, ignoring fences: ``ASSISTANT`` (prose), ``TOOL``, ``CODE``, or
    ``UNKNOWN`` when rules of two different owners both claim it.

    Fence state is the caller's business — see ``route_output``, which is the only thing that can
    know whether a row sits inside the model's own code block.
    """
    owners = {owner for owner, rx, _ in _RULES if rx.search(line)}
    if not owners:
        return ASSISTANT
    if len(owners) == 1:
        return next(iter(owners))
    return UNKNOWN


def _claimants(line: str) -> str:
    return ", ".join(f"{owner}:{why}" for owner, rx, why in _RULES if rx.search(line))


def is_tool_or_code_row(line: str) -> bool:
    """True when this row is rendered tool/result/code furniture rather than prose.

    The stream-ownership canary's question, kept as one call so ``scripts/cli_shape_rig.py`` can
    ask the PRODUCT rather than its own copy of the rules. ``UNKNOWN`` counts as furniture here:
    an ambiguous row is not prose, and the canary's claim is that the conversation carries no
    tool/code rows — a row two owners fight over has certainly not earned a place in it.
    """
    return classify_row(line) != ASSISTANT


#: A row that opens with a line number: `28`, `57 curses.wrapper(main)`, `9 import random`.
_LINE_NUMBERED = re.compile(r"^\s*(\d{1,4})(?:\s|$)")


#: Plain words in a row's remainder, once its line number is taken off.
_PLAIN_WORD = re.compile(r"[A-Za-z]{2,}")

#: Punctuation that only code carries. WITHOUT THIS the word count alone called real source prose:
#: qwen's actual message is 34 numbered rows and `29  k = stdscr.getch()` and `30  if k == ord('q'):`
#: are two identifier words each, so the fix stopped taking the very turn it was written for. Code
#: is full of two-word rows; what it also has is brackets, operators, quotes and dotted names, and
#: a walkthrough step — `open the file`, `save it` — has none of them.
#: `#` IS ONLY CODE AT THE START OF THE REMAINDER, and the precision is the whole point. A file
#: preview containing `28 # set up the screen` was not claimed at all, because a comment is words
#: with no code punctuation and one prose row disqualifies the turn — a leak, which is the safe
#: direction, but comments are not rare in source. Anchoring matters: `#` ANYWHERE would make
#: `2 see issue #42` non-prose, and a continuation list carrying that row plus one source row would
#: be deleted whole — the cell closed last commit, re-opened from the other side.
_CODE_PUNCT = re.compile(r"""^\s*#|[=(){}\[\]<>+*/%!&|"']|\.\w|::|:\s*$""")


def _row_is_prose(row: str) -> bool:
    """Is this numbered row a STEP a model wrote, rather than a line of a file?

    THE LAST CORNER OF THE CLASS, and the numbering alone could not reach it. `_is_one_based_run`
    catches a list counting from 1; a CONTINUATION list does not count from 1 —
    `3 open the file / 4 import random / 5 save it` — and fell to the preview side, where one
    source row took the whole turn. That is the one place this rule still resolved an ambiguity
    toward DELETING, against the trade the module states everywhere else.

    WHAT SEPARATES THEM IS THE OTHER ROWS. A file preview has no prose in it: every row is source,
    or a bare line number the capture cut, or a fragment like `return 0`. A walkthrough has STEPS —
    `open the file`, `save it`, `install the extras` — words that are not code and match no arm.
    Measured on every case in play: each preview's rows are arm-matches or one plain word; each
    list carries at least one row that is neither.

    Two words is the bar because `save it` and `run it` are steps. `import random` is also two
    words and is exempt for the only reason that can be principled here: it matches a source ARM.
    """
    if _SOURCE_AFTER_NUMBER.match(row):
        return False
    remainder = _LINE_NUMBERED.sub("", row, count=1)
    if _CODE_PUNCT.search(remainder):
        return False
    return len(_PLAIN_WORD.findall(remainder)) >= 2


def _is_one_based_run(numbers) -> bool:
    """Is this 1, 2, 3, … — a model's numbered LIST rather than a file's line numbers?

    THE DISCRIMINATOR THE DATA HAD ALL ALONG, and an audit found it after two passes of arguing
    about what follows the number. A model numbers its steps from 1 and counts up. A file preview
    carries the FILE's line numbers: arbitrary, usually gapped, rarely starting at 1. Measured on
    every case in play — qwen's 28/40/55/56/57, a 12/13/14 preview, a 3/4 preview and claude's 9
    and 13 are none of them 1-based runs; all six numbered instruction lists are.

    It is what finally separates `1 open the file / 2 import random / 3 save it` — a walkthrough
    where one step IS the line to add, and the arms were right about that row — from a preview.
    The arms decide whether a ROW is source; only the numbering decides whether the TURN is.

    ITS COST, STATED: a preview of a file's FIRST lines is 1, 2, 3 and is no longer claimed. That
    is coverage rather than safety, which is the trade this module makes everywhere, but it is real
    — rows numbered `1` do occur in the corpora (claude 7, opencode 1, kimi 49,
    #: qwen 13 —
    #: an earlier version of this paragraph carried claude 7 / kimi 49 / qwen 7, from an
    #: instrument that required CONTENT after the number and so dropped every bare `1` row;
    #: ONE_BASED_DISCRIMINATOR_COST derives the right figures from the corpora). It also makes the
    shebang arm unreachable, since a shebang is line 1 by definition; the arm was removed and the
    load-bearing guard is what said so.
    """
    return list(numbers) == list(range(1, len(numbers) + 1))

#: A line-numbered row whose REMAINDER is source rather than words. This is what stops the turn
#: rule below from eating a model's numbered list, and it was added because the first version DID:
#: `1 first thing / 2 second thing / 3 third thing` was routed CODE, and so was `13 people were in
#: the room and they all agreed`. Both are ordinary answers and both were deleted.
#: EVERY ARM MUST BE A SHAPE PROSE CANNOT TAKE, and two earlier versions of this proved how narrow
#: that is. A bare `import\b` ate `1 import the module first / 2 run it`. Then "structural" arms —
#: brackets, an assignment, a dotted call, `return` — ate EIGHT of ten ordinary numbered lists an
#: audit wrote, each one destroying the WHOLE message, because `route_output` returns an empty
#: conversation for a qualifying turn:
#:     `1 (optional) install the extras / 2 run the tests / 3 ship it`     the `(` arm
#:     `1 [beta] enable the flag`  ·  `1 {note} check the log`             the bracket arms
#:     `1 open the config / 2 DEBUG = true / 3 restart`                    the assignment arm
#:     `1 read the docs / 2 config.get(key) explains it / 3 done`          the dotted-call arm
#:     `1 press q / 2 return / 3 done`  ·  `1 """quoted""" / 2 next step`  `return` and docstring
#: Brackets, `=`, dots and `return` are PUNCTUATION before they are syntax. A numbered list whose
#: first item is parenthetical is one of the commonest things a model writes.
#:
#: SO ONLY THESE SURVIVE: a shebang, `def name(`, `class Name:`, an import whose module name ENDS
#: the row, a decorator, and a dotted call that is the ENTIRE remainder. The last one is what
#: claims qwen's `57 curses.wrapper(main)`; requiring it to consume the row is what stops it
#: claiming `2 config.get(key) explains it`, which continues into a sentence.
#:
#: DROPPED ON PURPOSE, and each costs coverage rather than safety: `return`, assignments, bare
#: brackets, and docstring rows. A preview whose only source row is `14 return 0` is no longer
#: claimed. That is the trade this module states everywhere else — a leak is visible and
#: recoverable, a deleted answer is neither.
#: NAMED ARMS, for the same reason ``_TALLY_TAIL_CLAUSES`` is named: this is the third time on this
#: card that a rule's panel has only exercised the clause last fixed, and an arm nobody grades is
#: an arm that deletes answers. ``test_every_numbered_source_arm_is_load_bearing`` removes each in
#: turn and requires the outcome to change.
_SOURCE_ARMS = (
    ("decorator", r"@\w+\s*(?:\([^)]*\))?\s*$"),
    # THE ROW MUST END AS A DEFINITION DOES. `def\s+\w+\s*\(` also matched `2 def main(scr) takes a
    # screen` and `class\s+\w+\s*[:(]` matched `2 class Foo: is it` — a model TALKING ABOUT code,
    # not code. The dotted-call arm already had to consume the row; these two did not.
    ("def name(...):", r"def\s+\w+\s*\([^)]*\)\s*(?:->[^:]*)?:\s*$"),
    ("class Name:", r"class\s+\w+\s*(?:\([^)]*\))?\s*:\s*$"),
    ("import module", r"import\s+[\w.]+\s*$"),
    ("from x import y", r"from\s+[\w.]+\s+import\s+[\w.,*\s]+$"),
    # The one that claims qwen's `57 curses.wrapper(main)`. It must consume the WHOLE remainder —
    # `2 config.get(key) explains it` continues into a sentence and is an ordinary list item.
    ("a dotted call that is the whole remainder", r"[\w.]*\w\.\w+\([^)]*\)\s*:?\s*$"),
)
_SOURCE_AFTER_NUMBER = re.compile(
    r"^\s*\d{1,4}\s+(?:" + r"|".join(p for _n, p in _SOURCE_ARMS) + r")")


def _is_numbered_source_turn(text: str) -> bool:
    """Is this WHOLE assistant message nothing but a numbered source preview?

    THE LEAK IS TURN-SHAPED AND THE DETECTOR IS ROW-SHAPED, which is why row rules could not reach
    it. qwen's is an entire assistant turn — `28` `40` `55` `56` `57 curses.wrapper(main)` — and so
    is claude's `9 import …`. Asked row by row, `28` is a number and nothing more; asked of the
    turn, five consecutive line numbers are a source preview and cannot be an answer.
    THE ROW-LEVEL ALTERNATIVE WAS SIZED AND REJECTED: relaxing `numbered file listing` from two
    spaces to one changes 230 verdicts and owns grok's workspace picker and hermes' status banner
    as CODE. This claims three turns in 103 across the eight corpora and owns them correctly.
    THE FENCE CASE IS COVERED BY THE ROW TEST, NOT BY A GUARD OF ITS OWN. This function had an
    explicit "any fence row means the model is writing, leave it alone" check, and a revert proved
    it unreachable: a ``` delimiter is not line-numbered, so a message containing one can never
    satisfy "every row opens with a line number". The check was dead and is gone; the BEHAVIOUR is
    pinned by ``NUMBERED_SOURCE_TURNS`` so it stays true whichever clause provides it.

    WHAT THE RULE ACTUALLY NEEDS:
      * AT LEAST ONE ROW MUST CARRY SOURCE. Numbers alone are not enough and the first version of
        this function proved it: with "every row starts with a number" as the whole test, `1 first
        thing / 2 second thing / 3 third thing` and `13 people were in the room and they all
        agreed` were both routed CODE. A model's numbered list is the commonest shape there is.
        So a qualifying turn needs a row whose REMAINDER is source — `57 curses.wrapper(main)`,
        `9 import …` — and a turn of bare numbers alone does not qualify.

    THAT LEAVES claude's `13` IN THE CONVERSATION, deliberately. Its whole body is one bare number,
    "how many lines?" is answered exactly that way, and an audit read it the same. It stays, and it
    stays recorded as the open residue of this leak.
    """
    rows = [r for r in str(text).splitlines() if r.strip()]
    if not rows:
        return False
    numbers = [_LINE_NUMBERED.match(r) for r in rows]
    if not all(numbers):
        return False
    if _is_one_based_run([int(m.group(1)) for m in numbers]):
        return False
    if any(_row_is_prose(r) for r in rows):
        return False
    return any(_SOURCE_AFTER_NUMBER.match(r) for r in rows)


def route_output(text: str) -> Routed:
    """Split one assistant output block into spans of exactly one owner each.

    Rows inside a ``` fence belong to the ASSISTANT unconditionally: the model writing a diff into
    a code block is answering, and a router that read those rows the way the canary counts them
    would delete the answer. Consecutive rows with the same owner merge into one span, so the
    conversation keeps its paragraph shape and a caller can report "12 tool rows" rather than
    twelve one-row findings.
    """
    if not text:
        return Routed(conversation="", spans=(), counts={})
    if _is_numbered_source_turn(text):
        # The whole turn is a source preview. Owned as one span so the record names the turn
        # rather than each of its rows — the row is not the thing that was wrong here.
        return Routed(conversation="", counts={CODE: 1},
                      spans=(Span(CODE, str(text), "numbered source turn"),))
    spans: list = []
    counts: dict = {}
    in_fence = False
    for raw in str(text).splitlines():
        stripped = raw.strip()
        if _FENCE_RE.match(stripped):
            in_fence = not in_fence
            owner, reason = ASSISTANT, "fence delimiter"
        elif in_fence:
            owner, reason = ASSISTANT, "inside the model's own code fence"
        else:
            owner = classify_row(raw)
            reason = _claimants(raw) if owner != ASSISTANT else ""
        counts[owner] = counts.get(owner, 0) + 1
        if spans and spans[-1].owner == owner:
            merged = Span(owner, spans[-1].text + "\n" + raw, spans[-1].reason or reason)
            spans[-1] = merged
        else:
            spans.append(Span(owner, raw, reason))
    conversation = "\n".join(s.text for s in spans if s.owner == ASSISTANT)
    return Routed(conversation=conversation.strip("\n"), spans=tuple(spans), counts=counts)


def record_routing(chat_id: str, routed: Routed, *, source=None) -> int:
    """Record EVERY span this stage took out of the conversation. Returns how many.

    It used to record only ``unknown``, and an audit named the consequence precisely: a tool/code
    FALSE POSITIVE was "not recoverable anywhere". That was true and it mattered more than the
    leak this stage closed — a leak adds visible rows an operator can see and ignore, while a
    false positive removes the model's answer. It removed three lines from a bulleted reply and
    dropped an all-bullet answer entirely, and nothing anywhere said so.

    So every routed span is recorded, with the rule that claimed it, and the conversation's
    absences become answerable. ``unknown`` still logs at WARNING (it is rare — 9 rows in 15,319
    of corpus); tool and code log at DEBUG, since on a busy pane they are the normal case.

    WHAT "ANSWERABLE" ACTUALLY MEANS HERE, because the honest scope is narrower than the sentence
    above sounds and an audit measured it: this is a BOUNDED, RECENT window. At most
    ``_QUARANTINE_CAP`` records per chat and ``_QUARANTINE_CHATS`` chats, so on a busy pane a
    destroyed paragraph is evicted after roughly two hundred routed spans. Ordinary spans are
    evicted before ``unknown`` ones, which buys the rare record more room but does not make the
    window infinite.

    It is no longer PROCESS-LOCAL: the record is written to disk, so a restart no longer drops it.
    Being precise about what that buys, because "durable" reads as "kept forever" and it is not —
    the disk tier carries the SAME ``_QUARANTINE_CHATS`` bound as memory, so it does not extend
    the window, it survives the process. Beyond the bound the answer is still gone; what changed
    is that restarting the observatory is no longer one of the ways to lose it.
    """
    taken = [s for s in routed.spans if s.owner != ASSISTANT]
    if not taken or not chat_id:
        return 0
    records = _QUARANTINE.setdefault(chat_id, [])
    _QUARANTINE.move_to_end(chat_id)
    while len(_QUARANTINE) > _QUARANTINE_CHATS:
        _QUARANTINE.popitem(last=False)
    for span in taken:
        records.append({"owner": span.owner, "rows": span.rows, "reason": span.reason,
                        "source": str(source or ""), "text": span.text[:400]})
        if span.owner == UNKNOWN:
            log.warning("chain: %s quarantined %d ambiguous row(s) — claimed by %s: %r",
                        chat_id, span.rows, span.reason, span.text[:120])
        else:
            log.debug("chain: %s routed %d row(s) to %s (%s): %r",
                      chat_id, span.rows, span.owner, span.reason, span.text[:120])
    # THE HORIZON, and it is stated rather than implied. When the cap bites, ORDINARY spans go
    # first: an audit measured that recording every tool and code span (rather than the 9 unknown
    # rows in 15,319 that the first version recorded) evicts a destroyed paragraph after roughly
    # 200 turns on a busy chat. Routine furniture must not push out the rare record — an
    # ``unknown`` span is the one nobody can reconstruct from the pane.
    if len(records) > _QUARANTINE_CAP:
        keep, over = [], len(records) - _QUARANTINE_CAP
        for rec in records:
            if over and rec["owner"] != UNKNOWN:
                over -= 1
                continue
            keep.append(rec)
        del keep[:max(0, len(keep) - _QUARANTINE_CAP)]   # all-unknown: fall back to plain FIFO
        records[:] = keep
    _persist(chat_id, records)
    return len(taken)


def _routing_path(chat_id: str):
    from . import store                                                 # noqa: PLC0415
    return store._safe(_ROUTING_DIR, f"{chat_id}.json")


def _persist(chat_id: str, records: list) -> None:
    """Write this chat's routed-span record. Never raises: a diagnostic that can break the write
    path it observes is worse than one that is occasionally missing."""
    global _pruned_this_process
    try:
        from . import store                                             # noqa: PLC0415
        # No mkdir here: ``common.atomic.atomic_write_text`` already creates the parent tree, and
        # a redundant one measured as dead code — removing it failed nothing. It went in on a
        # guess about why the first version of this wrote no file; the actual reason was that the
        # ``_persist`` call had not landed at all.
        path = _routing_path(chat_id)
        fresh = not path.exists()
        store._atomic_write_json(path, {"chat_id": chat_id, "routed": list(records)})
        # Two triggers, one each for a case the other cannot see: a NEW chat file is what grows
        # the directory, and the FIRST write of a process is the only chance to reclaim what a
        # previous process left. Both are bounded — once per chat and once per process — so the
        # scan does not ride on every routed span.
        if fresh or not _pruned_this_process:
            _pruned_this_process = True
            _prune_routing_dir(path.parent)
    except Exception as exc:                                            # noqa: BLE001
        log.debug("chain: could not persist the routing record for %s (%s)", chat_id, exc)


def _prune_routing_dir(directory) -> int:
    """Keep the ``_ROUTING_KEEP`` most recently written records, drop the rest. Returns the count
    removed.

    Deliberately narrow about what it will delete, because this run has already destroyed a
    directory it did not mean to: only regular files, only ``*.json``, only directly inside a
    directory whose own name is ``_ROUTING_DIR``, never following a symlink and never removing a
    directory. A pruner that can be pointed at the wrong path is a worse defect than the unbounded
    growth it fixes.
    """
    import os                                                           # noqa: PLC0415
    from pathlib import Path                                            # noqa: PLC0415

    directory = Path(directory)
    if directory.name != _ROUTING_DIR:
        log.debug("chain: refusing to prune %s — not the routing directory", directory)
        return 0
    entries = []
    with os.scandir(directory) as it:
        for entry in it:
            if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                continue
            entries.append((entry.stat(follow_symlinks=False).st_mtime, entry.name, entry.path))
    if len(entries) <= _ROUTING_KEEP:
        return 0
    # Least-recently-WRITTEN first, which is what the atomic replace stamps, and the disk analogue
    # of the dict's LRU order. Name breaks ties so the choice is deterministic.
    entries.sort()
    removed = 0
    for _mtime, _name, victim in entries[:len(entries) - _ROUTING_KEEP]:
        try:
            os.unlink(victim)
            removed += 1
        except OSError as exc:
            log.debug("chain: could not reclaim %s (%s)", victim, exc)
    if removed:
        log.debug("chain: reclaimed %d routing record(s), keeping %d", removed, _ROUTING_KEEP)
    return removed


def routed_report(chat_id: str, *, durable: bool = True) -> list:
    """Everything this stage took out of the chat's conversation, newest last.

    Reads the DURABLE record when this process has nothing in memory for the chat — which is the
    case that matters, since the question is usually asked after a restart.
    """
    live = list(_QUARANTINE.get(chat_id, ()))
    if live or not durable:
        return live
    try:
        import json                                                     # noqa: PLC0415
        from pathlib import Path                                        # noqa: PLC0415
        path = Path(_routing_path(chat_id))
        if path.exists():
            return list(json.loads(path.read_text(encoding="utf-8")).get("routed") or ())
    except Exception as exc:                                            # noqa: BLE001
        log.debug("chain: could not read the routing record for %s (%s)", chat_id, exc)
    return []


def quarantine_report(chat_id: str) -> list:
    """The ``unknown`` subset — the read side of the route invariant 8 asks for."""
    return [rec for rec in routed_report(chat_id) if rec.get("owner") == UNKNOWN]


def quarantine_clear(chat_id=None) -> None:
    """Forget the in-memory record. The DURABLE one is left alone on purpose: tests clear between
    cases, and a helper that also deleted the artifact would make every durability test pass by
    erasing the thing it checks."""
    _QUARANTINE.clear() if chat_id is None else _QUARANTINE.pop(chat_id, None)
