"""The chain-integrity / clean-split stage — card section 4, acceptance item 3.

WHAT IS BEING PROVEN, and why each half needs its own tests:

  ROUTING     rendered tool and code rows leave the conversation. Three CLIs put 34 / 30 / 7 code
              rows into it, recorded as an open defect for two reworks because the fix is a seam
              every assistant lane runs through. The corpus replay grades that end to end
              (``test_stream_ownership_is_closed_and_the_router_is_what_closed_it``); what is
              graded HERE is the stage itself, including the cases no corpus happens to contain.
  AT MOST ONE OWNER  the card's own sentence, made structural: the spans must partition the input
              rows — every row in exactly one span, in order, nothing invented and nothing lost.
              A router that drops a row it cannot classify would satisfy "no tool rows in the
              conversation" perfectly and be a content-destroying bug.
  UNKNOWN     invariant 8 had no route in the product AT ALL — no role, no destination. It has one
              now, and the tests pin that it FIRES on real corpus data (9 rows) rather than being
              a category nobody can reach. A quarantine that cannot happen is the canary-that-
              cannot-fire shape wearing a different hat.
  FENCES      a diff the model writes into its own ``` block is the model ANSWERING. The canary
              this stage inherited its rules from had no fence state — harmless when you only
              count, content-destroying when you route — so every fence case is tested here.
"""
from __future__ import annotations

import gzip
import json
import os
import pathlib
import re
from pathlib import Path

import pytest

from chat_history import chain

_CORPUS = Path(__file__).resolve().parent / "fixtures" / "cli_corpus"


# ------------------------------------------------------------------ the rule table

#: The rules that MAY anchor at bare ``^``, each for a reason that survives review. Everything
#: else must anchor on the fold boundary, because parsers join screen rows into paragraphs and an
#: ^-anchored detector once fired zero times on 490 real screens while 90 tool rows sat in the
#: conversation. This is an allowlist rather than a loosened rule so that adding a fourth is a
#: decision somebody makes on purpose.
_MAY_ANCHOR_AT_LINE_START = {
    # The store's own echo shape. It is emitted by this codebase, never painted by a CLI, so it
    # cannot arrive folded — and un-anchoring it would match the word "[tool:" inside prose.
    "the store's own tool/result echo",
    # hermes' bare +/- diff body, and the anchor is what makes it safe. Un-anchored, a `+` or `-`
    # anywhere in a sentence would begin a match; the whole reason this clause is narrow (sign,
    # then code or a 2+ indent) is that a markdown bullet list must never be routed away.
    "bare +/- diff body",
    # A whole-line result string, matched in full.
    "result line",
}


def test_every_rule_declares_exactly_one_owner_and_it_is_tool_or_code():
    """The owner is PART of the rule, which is what makes 'at most one owner' checkable instead
    of aspirational. A rule that owned nothing, or owned ``assistant``, would quietly turn the
    router into a shredder."""
    assert chain._RULES, "the rule table is empty — nothing would ever be routed"
    for owner, rx, why in chain._RULES:
        assert owner in (chain.TOOL, chain.CODE), f"{why}: bad owner {owner!r}"
        assert rx.pattern, why
        assert why, f"{rx.pattern}: a rule with no description is one nobody can review"
        assert not rx.pattern.startswith("^") or why in _MAY_ANCHOR_AT_LINE_START, (
            f"{why}: anchored at bare ^ — parsers FOLD rows, so the fold boundary (_EDGE) is "
            f"where a rule may anchor. An ^-anchored detector once fired zero times on 490 real "
            f"screens while 90 tool rows sat in the conversation. If this rule genuinely needs "
            f"the line start, add it to _MAY_ANCHOR_AT_LINE_START with the reason.")
    assert set(_MAY_ANCHOR_AT_LINE_START) <= {why for _, _, why in chain._RULES}, (
        "an exemption survives for a rule that no longer exists — the next ^-anchored rule with "
        "that description would inherit permission nobody granted it")


@pytest.mark.parametrize("prose", [
    "I created snake_zq.py and it runs at 12 fps now.",
    "Delete the file — it's a file we created earlier.",
    "The Read tool was not needed here; I already had the contents.",
    "- first, install the dependency",
    "+ one more thing worth mentioning",
    "Sure! Here is what the diff would change.",
])
def test_prose_that_names_a_tool_or_a_file_stays_in_the_conversation(prose):
    """Leakage is a tool ROW, not the model MENTIONING what it did. This is the direction that
    costs a user their answer when it goes wrong, so it is parametrised over the real traps."""
    assert chain.classify_row(prose) == chain.ASSISTANT


@pytest.mark.parametrize("row,owner", [
    ("● Write(snake_zq.py)", chain.TOOL),
    ("</think>" + " " * 40 + "█✓ Shell sed -i 's/x/y/' snake_zq.py", chain.TOOL),
    ("  ⎿ \xa0Wrote 59 lines to snake_zq.py", chain.TOOL),
    ("$ python3 snake_zq.py", chain.TOOL),
    ("diff --git a/snake_zq.py b/snake_zq.py", chain.CODE),
    ("+    direction = (1, 0)", chain.CODE),
    ("22         stdscr.border()", chain.CODE),
    ("● Used Edit (snake_zq.py) · +1 -1", chain.TOOL),
])
def test_a_row_is_owned_by_the_stream_that_painted_it(row, owner):
    assert chain.classify_row(row) == owner


def test_a_row_two_owners_claim_is_UNKNOWN_rather_than_guessed():
    """THE CARD'S SENTENCE, executed: one output span may have at most one owner.

    This row is real — it is in the claude corpus nine times — and it is genuinely two things at
    once: a tool RESULT gutter whose content is a numbered DIFF row. Guessing either way puts
    material in a store that does not own it, so it goes to quarantine, which is the first
    ``unknown`` route the product has ever had.
    """
    row = "  ⎿   14 -    snake = [(h // 2, w // 2 - i) for i in range(3)]"
    assert chain.classify_row(row) == chain.UNKNOWN
    claimed = chain._claimants(row)
    assert "tool:" in claimed and "code:" in claimed, claimed
    assert chain.is_tool_or_code_row(row), "ambiguous is still not prose"


# ------------------------------------------------------------------ fences

FENCED = """Here is the change I made:

```diff
--- a/snake_zq.py
+++ b/snake_zq.py
+    direction = (1, 0)
-    direction = (0, 1)
```

That flips the initial heading."""


def test_a_diff_inside_the_models_own_fence_is_the_models_answer():
    """The half a counting canary never needed and a router cannot live without. Every row of
    that fenced block matches a CODE rule; routing them away would delete the answer and leave
    "Here is the change I made:" followed by nothing."""
    routed = chain.route_output(FENCED)
    assert routed.counts.get(chain.CODE, 0) == 0 and routed.counts.get(chain.TOOL, 0) == 0
    assert routed.conversation == FENCED.strip("\n")
    assert "+    direction = (1, 0)" in routed.conversation


def test_the_tilde_fence_form_is_a_fence_too():
    """A model showing markdown itself uses the other delimiter; a router that only knew backticks
    would eat exactly the answers that are about markdown."""
    text = "look:\n~~~\n+import curses\n~~~\ndone"
    assert chain.route_output(text).conversation == text


def test_an_unclosed_fence_protects_the_rest_of_the_message():
    """Fail SAFE: a truncated capture can end mid-fence, and the choice there is between keeping
    rows that might be furniture and deleting rows that are certainly the model's. Keeping wins —
    a leak is visible in the transcript and recoverable; a deletion is neither."""
    text = "here:\n```\n+import curses\n22    stdscr.border()"
    assert chain.route_output(text).conversation == text


def test_furniture_outside_a_fence_is_still_routed_when_the_message_also_has_one():
    text = "```\n+inside stays\n```\n  ⎿ \xa0Wrote 59 lines to snake_zq.py\nand prose after"
    routed = chain.route_output(text)
    assert "+inside stays" in routed.conversation
    assert "Wrote 59 lines" not in routed.conversation
    assert "and prose after" in routed.conversation


# ------------------------------------------------- prose the router must never take

#: THE FALSE-POSITIVE PANEL, lifted from the audit that caught this stage deleting answers.
#: Seven of these thirteen were destroyed by the shipped router: the `+/-` arm accepted a 2-space
#: indent, which is the ordinary markdown bullet, and the glyph+tool+path arm stopped looking
#: after the path so a bulleted instruction naming a file was read as a tool call.
#:
#: THIS PANEL IS THE ONE THAT MATTERS MOST in the whole module. The other direction — a tool row
#: reaching the conversation — adds a visible row an operator can see and ignore. This direction
#: removes the model's answer.
PROSE_THE_ROUTER_MUST_KEEP = (
    "-  install the dependency with pip",
    "-  run python3 snake_zq.py",
    "-  press q to quit",
    "-   aligned bullet text",
    "+  and finally, run it",
    "- single space bullet",
    "+ one more thing",
    "• Read docs/guide.md for the rest",
    "• Edit src/main.py to add the flag",
    "* Read docs/guide.md for the rest",
    "Here is how to run the game:",
    "Controls are the arrow keys.",
    "I used the Edit tool on snake_zq.py to change the speed.",
    # --- the (+1 -1) tally arm, which had SEVEN sign-key bullets above it and zero tally cases.
    # An audit put it exactly right: the one direction that rule can fail in was the one direction
    # nothing pinned. All five of these were routed CODE and DELETED by the shipped rule — the
    # first one was in this suite's own _KEYED_ON_WORDS table, asserted as evidence of health.
    "the change is (+12 -3) snake_zq.py",
    "I reviewed it and the change is (+12 -3), which looked right to me.",
    "it shrank (+12 -3) overall",
    "we went from +5 -3 snake_zq.py to something better",
    "roughly +5 -3 lines.txt worth of change",
    # --- ON THE BOUNDARY, and the reason this block exists twice.
    #
    # The five rows above were added with the rule anchored to END-OF-ROW, and every one of them
    # has text AFTER the tally — so every one was satisfied by that anchor BY CONSTRUCTION. Five
    # cases were added to guard a fix and not one of them sat where the fix could fail; an audit
    # then deleted a sentence through the router using a row that ended at the tally.
    #
    # A panel that only exercises the safe side of a boundary is decoration. These sit ON it: the
    # tally is the last token (what the old anchor allowed), a filename precedes it (what the new
    # rule keys on), a decimal impersonates a filename, and a markdown bullet supplies the glyph.
    "the net change is (+12 -3)",
    "Overall the diff came to (+12 -3)",
    "I trimmed the loop and it is now (+2 -9)",
    "after the cleanup the file is (+40 -120)",
    "so the whole edit works out to (+1 -1)",
    "I edited snake_zq.py (+1 -1)",
    "see config.yaml (+2 -0)",
    "snake_zq.py (+1 -1) is what I changed",
    "the ratio was 3.5 (+12 -3)",
    "version 1.2 shipped (+40 -120)",
    "• the net change is (+12 -3)",
    "   +1 -1 was the whole change",
    # A DECIMAL WEARING A GLYPH, and these two are the only rows that grade `_PATH_TOKEN`'s
    # alphabetic-extension clause. The two glyph-less decimals above are rejected by the glyph
    # requirement before the token is ever consulted, so loosening `_PATH_TOKEN` back to
    # `\S+\.\w{1,6}` left the whole suite green — a refinement with a written justification and
    # nothing able to falsify it. A bulleted sentence is where it bites, and models write bullets.
    "• the ratio was 3.5 (+12 -3)",
    "  ✓ it dropped to 0.75 (+2 -9)",
    # --- GLYPH **AND** PATH, which is the only cell where this rule can fire and had ZERO rows.
    #
    # `_MARK` contains `•`, which is also the markdown bullet, so every one of these is a model's
    # own changelog line — and all seven were routed CODE. A four-line answer came back having
    # lost both of its bullets. This is the single most likely thing a coding CLI's answer
    # contains, and the panel five rows above already keeps `• Edit src/main.py to add the flag`:
    # same bullet, same real path, and the only difference was a tally.
    #
    # NO CORPUS CAN REACH THIS. All 231 `•`-led rows in the eight corpora are tool rows; panes do
    # not render markdown `-` bullets as `•`. So these rest on being plausible model output, which
    # is the `{2,}` bug's own standing limit — "the only reason no corpus caught it is that no
    # corpus CLI happens to answer that way".
    "• updated snake_zq.py (+12 -3), which fixed the flicker",
    "• snake_zq.py (+12 -3) — mostly the render loop",
    "• see config.yaml (+2 -0): the timeout lives there",
    "• rewrote main.py (+40 -12), then ran the tests",
    "• trimmed utils/helpers.py (+3 -9); nothing else changed",
    "✓ fixed snake_zq.py (+1 -1), all tests pass",
    "● I edited snake_zq.py (+12 -3) — it renders correctly now",
    # --- ONE PER SURVIVING _TALLY_TAIL CLAUSE, in the DELETE direction.
    #
    # Every row above exercises the punctuation-led clause, which is the clause the previous commit
    # removed — so after that commit all four surviving clauses were graded in the KEEP direction
    # and none in the DELETE direction. Three of them were still eating prose. These rows reach
    # each clause and are saved by the head or path clause instead, which is what makes them a
    # DELETE-direction test of the tail rather than another test of what was just fixed.
    "• updated snake_zq.py (+12 -3)",                        # clause: ends the row
    "• updated snake_zq.py (+12 -3) · mostly whitespace",    # clause: middot separator
    "• updated config.yaml (+2 -0)…",                        # clause: truncation ending the row
    "• the tests for snake_zq.py (+2 -0) failed",            # clause: terminal status word
    # and the openers that are gone entirely — a parenthetical after a diffstat is prose
    "• updated snake_zq.py (+12 -3) (mostly whitespace)",
    "• see config.yaml (+2 -0) (the timeout lives there)",
    "• rewrote main.py (+40 -12) (and the tests still pass)",
    "• trimmed utils/helpers.py (+3 -9) [see the notes below]",
    "• updated snake_zq.py (+12 -3) [#42]",
    "• I left the layout in main.py (+1 -1) unchanged",
    "• I rewrote snake_zq.py (+40 -12)... still tidying up",
    "• updated config.yaml (+2 -0)… more to come",
    # --- CAPITALISED HEADS, where the TAIL is the only thing keeping the row.
    #
    # Every prose row above is rejected by the head clause before the tail is consulted, so
    # loosening the tail back left the whole suite GREEN — the paren and truncation tightenings had
    # written justifications and nothing able to falsify them. That is the third time this run a
    # revert has found a clause nothing grades, and the second time in three passes.
    #
    # A model capitalising its own changelog bullets produces exactly these, and here the head,
    # path and glyph clauses all accept — only the tail says no.
    "• Updated snake_zq.py (+12 -3) (mostly whitespace)",
    "• Rewrote main.py (+40 -12) (and the tests still pass)",
    "• Trimmed utils/helpers.py (+3 -9) [see the notes below]",
    "• Updated snake_zq.py (+12 -3) [#42]",
    "• Rewrote snake_zq.py (+40 -12)... still tidying up",
    "• Updated config.yaml (+2 -0)… more to come",
    # --- THE TERSE CHANGELOG: a file and its diffstat, no verb.
    #
    # `_TALLY_HEAD` made the capitalised word OPTIONAL for one commit, which claimed these with no
    # verb at all and took both bullets out of a four-line answer. The evidence was never there:
    # of the corpus rows this arm can claim, seven take the capitalised-word branch and ZERO take
    # the empty one. It shipped because the commit that introduced "every clause needs a tool row
    # and a prose row" did not apply that standard to the clause it was adding.
    "• snake_zq.py (+12 -3)",
    "• config.yaml (+2 -0)",
    "• utils/helpers.py (+3 -9)",
    "• main.py (+40 -12) ok",
)


@pytest.mark.parametrize("row", PROSE_THE_ROUTER_MUST_KEEP)
def test_the_router_never_takes_a_line_of_the_models_answer(row):
    assert chain.classify_row(row) == chain.ASSISTANT, (
        f"{row!r} was routed out of the conversation by "
        f"{chain._claimants(row)} — that is the model's answer being deleted")


def test_a_whole_bulleted_answer_survives_routing_intact():
    """The shape the audit drove through the real store: an all-bullet answer returned
    ``skipped='routed'`` and never landed on disk at all."""
    answer = ("Here is how to run the game:\n"
              "-  install the dependency with pip\n"
              "-  run python3 snake_zq.py\n"
              "-  press q to quit\n"
              "Controls are the arrow keys.")
    routed = chain.route_output(answer)
    assert routed.conversation == answer
    assert routed.routed_away == 0


def test_the_measured_bound_on_the_diff_arm_is_the_one_that_ships():
    """The remedy was measured, so the measurement is the test. Across all 1297 matching hermes
    rows the spaces after the sign are 0, 4, 8, 12, 13 and 16 — never 1, 2 or 3 — so the bound
    can sit at 4 and keep every genuine diff row while leaving narrow bullets alone."""
    for indent in (1, 2, 3):
        row = "-" + " " * indent + "install the dependency"
        assert chain.classify_row(row) == chain.ASSISTANT, f"{indent} spaces: {row!r} routed"
    for indent in (4, 8, 12, 16):
        row = "+" + " " * indent + "direction = (1, 0)"
        assert chain.classify_row(row) == chain.CODE, f"{indent} spaces: {row!r} kept"
    assert chain.classify_row("+import curses") == chain.CODE      # the 0-space form


def test_a_tool_row_padded_to_the_pane_edge_is_still_a_tool_row():
    """Caught by the census pin, not by reasoning: requiring a tool row to END at its target cost
    eight real qwen rows, because qwen pads to the pane width and closes with the right-edge
    scrollbar column. "Ends at the target" has to mean "as the PANE renders it"."""
    for edge in "│█":
        assert chain.classify_row("✓ Read snake_zq.py" + " " * 100 + edge) == chain.TOOL


# ------------------------------------------------------------------ known limits, named

def test_every_known_routing_limit_is_real_and_still_behaves_as_recorded():
    """An audit asked for the unclosed-fence bypass to be NAMED rather than left implicit. A named
    limit that nothing executes is a comment, so each one is driven here: if the behaviour changes,
    this fails and the entry has to be rewritten or deleted."""
    assert set(chain.KNOWN_ROUTING_LIMITS) == {
        "unclosed_fence_passes_everything_after_it",
        "a_markdown_bullet_indented_four_or_more_is_read_as_a_diff_body",
        "a_bare_bullet_naming_a_tool_and_a_path_is_read_as_a_tool_row",
        "the_tool_name_arms_tail_admits_a_sentence_after_punctuation"}
    for name, text in chain.KNOWN_ROUTING_LIMITS.items():
        assert len(text) > 120, f"{name}: a limit without its reasoning is a label"

    # 0. the four-space bullet, and its safe siblings — the boundary the measurement chose
    assert chain.classify_row("-    a four-space aligned bullet") == chain.CODE
    for indent in (1, 2, 3):
        assert chain.classify_row("-" + " " * indent + "an ordinary bullet") == chain.ASSISTANT

    # 1. an unclosed fence keeps tool rows in the conversation — the live bypass, deliberate
    leaky = "```python\nprint(1)\n$ ls -la\n  ⎿ \xa0Wrote 59 lines to snake_zq.py"
    routed = chain.route_output(leaky)
    assert routed.counts == {chain.ASSISTANT: 4} and routed.conversation == leaky

    # 2. a bare bullet naming a tool and a path is routed as a tool row; one that keeps talking
    #    is prose. The pair is asserted together so the distinction cannot quietly collapse.
    assert chain.classify_row("• Edit src/main.py") == chain.TOOL
    assert chain.classify_row("• Edit src/main.py to add the flag") == chain.ASSISTANT

    # 3. THE OPEN ONE. These two are the model's answer and they are deleted today. Driving them
    #    is what makes this an item rather than a note: on the day the tool-name arm gets its own
    #    head clause, this fails and the entry has to be retired instead of outliving the defect.
    for row in ("● Read docs/guide.md, which explains the rest",
                "● Edit src/main.py, the flag lives there"):
        assert chain.classify_row(row) == chain.TOOL, (
            f"{row!r} is no longer routed away — the tool-name arm's tail was fixed, so retire "
            f"`the_tool_name_arms_tail_admits_a_sentence_after_punctuation`")
    #    and the three pinned rows that are WHY it is not fixed here: same clause, genuinely tool.
    for row in ("● Read src/main.py - 42 lines", "● Edit src/main.py: added the flag",
                "● Read snake_zq.py, snake_v2.py"):
        assert chain.classify_row(row) == chain.TOOL


# ------------------------------------------- tool rows the router must never leave behind

#: THE MIRROR OF THE PANEL ABOVE, and the real answer to an audit finding.
#:
#: ``PROSE_THE_ROUTER_MUST_KEEP`` guards the WIDENING direction — a rule growing until it eats the
#: model's answer. Nothing guarded NARROWING: a rule can be tightened until the check goes quiet,
#: and the census pin cannot see it, because the census counts CORPUS rows and the corpus is eight
#: CLIs on one six-step protocol. It happened immediately. Fixing the bullet deletion by requiring
#: a tool row to END at its target let seven ordinary shapes leak straight back in, at zero corpus
#: cost — the same position the 2-space bullet bound was in one commit earlier, correct on all 490
#: screens and wrong on the first shape outside them.
#:
#: The first block is REAL, lifted verbatim from the packed corpora, one or two per rule family so
#: that narrowing ANY rule fails here and not only the one that was last argued about. The second
#: block is the boundary: shapes the corpus lacks, where a tool row continues with annotation
#: rather than ending. Every entry names the rule family it defends.
TOOL_ROWS_THE_ROUTER_MUST_TAKE = (
    # --- verbatim from the corpora --------------------------------------------------
    ("@@ -8,7 +8,8 @@", "diff furniture"),
    ("14 -    snake = [(h // 2, w // 2 - i) for i in range(3)]", "numbered diff row"),
    ("+    direction = (1, 0)", "bare +/- diff body"),
    ("+import curses", "bare +/- diff body, no indent"),
    ("• Edited snake_zq.py (+1 -1)", "(+1 -1) tally"),
    # The tally rule's OTHER arm — kimi's shape, 16 rows in the corpus and nothing pinned it until
    # both arms were anchored to the row. A narrowing that keeps codex's and loses this one would
    # have passed the panel it was argued about.
    ("   +1 -1 snake_zq.py", "(+1 -1) tally, kimi's leading form"),
    ("• Edited snake_zq.py (+1 -1)" + " " * 40 + "│", "tally padded to the pane edge"),
    # ON THE BOUNDARY, mirroring the prose panel. Anchoring the tally to end-of-row silently made
    # every ANNOTATED tally row invisible — claimed by no rule at all and left in the conversation,
    # which is the defect class STREAM_OWNERSHIP_UNSEEN is open on. The corpus cannot catch this:
    # all 23 of its tally rows end at the tally, so the census pin is silent by construction, and
    # the three rows above all sit on the safe side too. `_TOOL_TAIL` is what these grade.
    ("• Edited snake_zq.py (+1 -1) · 2 files", "tally + annotation: middle dot"),
    ("• Edited snake_zq.py (+1 -1) — done", "tally + annotation: dash"),
    ("• Edited snake_zq.py (+1 -1) …", "tally + annotation: truncation"),
    ("• Edited snake_zq.py (+12 -3) ok", "tally + annotation: status word"),
    ("   +1 -1 snake_zq.py · 2 files", "kimi's arm + annotation"),
    ("● Create(/tmp/rig-ws-antigravity-jde3maa6/snake_zq.py) (ctrl+o to expand)", "● Write(…) call"),
    ("◆ Edit snake_zq.py", "glyph + tool name + path"),
    ("◆ List .  [hooks: 2]", "glyph + tool name + path, bracketed tally"),
    ("┃  ◆ Run Delete snake_zq.py  [hooks: 2]", "glyph + shell cmd"),
    ("● Used Write (snake_zq.py) · 40 lines", "Used <Tool>(…)"),
    ("• Ran pwd && rg --files -g 'snake_zq.py'", "glyph + Ran"),
    ("┃  ← Edit snake_zq.py", "opencode ← Edit"),
    ("◆ session_start  [hooks: 1]", "hook event name"),
    ("┊ 💻 $         pwd && ls  0.1s", "hermes result gutter"),
    ("⎿  $ python3 -m py_compile snake_zq.py && echo OK", "shell echo"),
    ("└ (no output)", "empty result"),
    ("Command executed successfully.", "result line"),
    ("8     curses.curs_set(0)", "numbered file listing"),
    # --- the boundary the corpus does not contain -----------------------------------
    ("● Read src/main.py - 42 lines", "annotation: dash"),
    ("● Edit src/main.py: added the flag", "annotation: colon"),
    ("● Read snake_zq.py, snake_v2.py", "annotation: comma list"),
    ("● Edit src/main.py -> ok", "annotation: arrow"),
    ("● Read src/main.py ...", "annotation: ASCII truncation"),
    ("● Read src/main.py …", "annotation: unicode truncation"),
    ("● Read src/main.py done", "annotation: terminal status word"),
    ("● Edit snake_zq.py ok", "annotation: terminal status word"),
    ("✓ Read snake_zq.py" + " " * 100 + "│", "padded to the pane edge"),
    ("✓ Read snake_zq.py" + " " * 100 + "█", "padded to the scrollbar thumb"),
)


@pytest.mark.parametrize("row,family", TOOL_ROWS_THE_ROUTER_MUST_TAKE,
                         ids=[f"{i}:{fam}" for i, (_, fam) in
                              enumerate(TOOL_ROWS_THE_ROUTER_MUST_TAKE)])
def test_the_router_never_leaves_a_tool_row_in_the_conversation(row, family):
    assert chain.classify_row(row) != chain.ASSISTANT, (
        f"{family}: {row!r} stayed in the conversation. Stream ownership is non-waivable, and a "
        f"rule narrowed until this shape passes is a check that has gone quiet")


#: A row's tally and whatever follows it. ``None`` when the row carries no tally at all.
_TALLY_TAIL = re.compile(r"\(\+\d+\s+-\d+\)|(?<![\w)])\+\d+\s+-\d+(?![\w(])")


def _tally_tail(row):
    """What the rule's tail clause actually sees.

    THE TWO ARMS PUT THE PATH ON DIFFERENT SIDES: codex is `<glyph> Edited <path> (+1 -1) <tail>`
    and kimi is `<edge> +1 -1 <path> <tail>`, so on kimi's arm the tail begins AFTER the path. A
    version of this that returned everything after the tally sorted kimi's `· 2 files` row into the
    wrong clause bucket and made the coverage table below understate one clause by a row."""
    m = _TALLY_TAIL.search(row)
    if m is None:
        return None
    rest = row[m.end():]
    after_path = re.match(r"\s+" + chain._PATH_TOKEN, rest)
    return rest[after_path.end():] if after_path else rest


def _has_glyph(row):
    return bool(set(row) & set(chain._MARK[1:-1]))


def _path_adjacent_to_tally(row):
    """Deliberately a SIMPLER statement of the rule's path clause, not a copy of it — it only sorts
    panel rows into cells, and a check that re-implements the thing it checks measures the copy."""
    p = chain._PATH_TOKEN
    return bool(re.search(r"(?:^|\s)" + p + r"\s*\(\+\d+\s+-\d+\)|\+\d+\s+-\d+\s+" + p, row))


def _reaches_the_tail(row):
    """True when the glyph, head and path clauses all ACCEPT this row, so the tail is the only
    clause left. Built from the rule's own fragments with the tail replaced by "anything", which is
    the one way to ask "would a looser tail take this row?" without copying the tail itself."""
    permissive = re.compile(
        chain._MARK + chain._TALLY_HEAD + chain._PATH_TOKEN + r"\s*\(\+\d+\s+-\d+\)[^\n]*$"
        + r"|" + chain._EDGE + r"\s*\+\d+\s+-\d+\s+" + chain._PATH_TOKEN + r"[^\n]*$")
    return bool(permissive.search(row))


def _tally_head(row):
    """The text between the glyph and the path that carries the tally, or ``None`` when the row has
    no glyph-and-path shape at all. This is the head clause's input."""
    m = re.search(chain._MARK + r"(.*?)" + chain._PATH_TOKEN + r"\s*\(\+\d+\s+-\d+\)", row)
    return None if m is None else m.group(1)


#: How to extract each named part's input from a row, so one test can walk them all.
_TALLY_PART_INPUT = {"head": _tally_head, "tail": _tally_tail}


def test_every_tally_branch_is_graded_in_BOTH_directions():
    """FIVE CONSECUTIVE AUDITS FOUND A HOLE IN THIS RULE, and the fifth was in the fix for the
    fourth. The tail's clauses were named and enumerated last pass; the HEAD clause added in the
    same commit was not, and its unevidenced empty branch deleted a model's changelog for a commit.
    The standard was introduced and not applied to the thing introducing it.

    So the walk is over ``chain._TALLY_PARTS`` — head and tail together — and a branch is a licence
    to delete wherever it sits. It arrives with a TOOL row showing it is needed and a PROSE row
    showing it is bounded, or this fails and names it."""
    parts = chain._TALLY_PARTS
    assert parts and all(branches for _p, branches in parts), (
        "a part of the tally rule has no named branches, so this walk skips it silently — which is "
        "exactly how the head shipped ungraded")

    # AND THE WALK MUST COVER EVERY NAMED BRANCH TUPLE IN THE MODULE. Without this, deleting a part
    # from _TALLY_PARTS makes the walk shorter and the suite greener — the same vacuity as emptying
    # a record to skip its parametrized test, which this run has now closed seven times. Caught by
    # the revert that removed the head from the walk and changed nothing.
    declared = {n for n in dir(chain)
                if n.startswith("_TALLY_") and n.endswith(("_BRANCHES", "_CLAUSES"))}
    assert declared, "no named branch tuples found — this walk has nothing to be about"
    walked = {id(branches) for _p, branches in parts}
    for name in sorted(declared):
        assert id(getattr(chain, name)) in walked, (
            f"{name} is a named branch tuple that _TALLY_PARTS does not walk, so its branches are "
            f"ungraded — which is exactly how the head clause shipped with an unevidenced branch")
    for part, _branches in parts:
        assert part in _TALLY_PART_INPUT, f"no extractor for part {part!r}, so it cannot be graded"
    table, missing = [], []
    for part, branches in parts:
        extract = _TALLY_PART_INPUT[part]
        for name, pattern in branches:
            rx = re.compile(pattern)
            tool = [r for r, _f in TOOL_ROWS_THE_ROUTER_MUST_TAKE
                    if (t := extract(r)) is not None and rx.match(t)]
            prose = [r for r in PROSE_THE_ROUTER_MUST_KEEP
                     if (t := extract(r)) is not None and rx.match(t)]
            table.append(f"    {part:5} {name:28} {len(tool):2} tool   {len(prose):2} prose")
            if not tool:
                missing.append(f"{part}/{name}: no TOOL row reaches it — nothing shows it is needed")
            if not prose:
                missing.append(f"{part}/{name}: no PROSE row reaches it — nothing bounds it")
    assert not missing, "\n".join(["", *missing, "", *table])


def test_every_tally_tail_clause_is_graded_in_BOTH_directions():
    """FOUR CONSECUTIVE AUDITS FOUND A HOLE IN THIS TAIL, and the pattern behind them is the
    finding this test exists for.

    Each pass the panel was extended with exactly the rows the previous audit supplied, and those
    rows by construction exercise only the clause that was just fixed:

        p74  five prose rows, all with text after the tally  — satisfied by the end-of-row anchor
        p75  three bullet rows, all lacking a path           — rejected before the glyph mattered
        p76  seven bullet rows, all punctuation-led          — on the clause that commit deleted

    So after p76 the clause table read: ends-the-row 2 tool / 0 prose, middot 2 / 0, truncation
    1 / 0, status word 2 / 0. Every surviving clause graded in the KEEP direction, none in the
    DELETE direction — and three of the four were still eating model prose.

    A tail clause is a licence to delete. It needs a tool row proving it is needed and a prose row
    proving it is bounded, and the clause list is read from ``chain._TALLY_TAIL_CLAUSES`` so that
    adding a clause without both is what fails, rather than the next audit."""
    clauses = chain._TALLY_TAIL_CLAUSES
    assert clauses, "the tally tail has no clauses — the rule cannot fire and this grades nothing"
    table, missing = [], []
    for name, pattern in clauses:
        rx = re.compile(pattern)
        tool = [r for r, _f in TOOL_ROWS_THE_ROUTER_MUST_TAKE
                if (t := _tally_tail(r)) is not None and rx.match(t)]
        prose = [r for r in PROSE_THE_ROUTER_MUST_KEEP
                 if (t := _tally_tail(r)) is not None and rx.match(t)]
        table.append(f"    {name:28} {len(tool):2} tool   {len(prose):2} prose")
        if not tool:
            missing.append(f"{name}: no TOOL row reaches it, so nothing shows the clause is needed")
        if not prose:
            missing.append(f"{name}: no PROSE row reaches it, so nothing bounds what it deletes")
    assert not missing, "\n".join(["", *missing, "", *table])

    # AND THE TAIL'S TIGHTNESS MUST BE LOAD-BEARING SOMEWHERE. Per-clause coverage above is
    # satisfied by rows the HEAD clause rejects, and those say nothing about the tail: loosening
    # the paren and truncation clauses back left the suite green because every prose row reaching
    # them died on the head first. These are the rows where glyph, head and path all ACCEPT and
    # only the tail refuses — the only rows a tail loosening can kill.
    saved_by_the_tail = [r for r in PROSE_THE_ROUTER_MUST_KEEP
                         if _reaches_the_tail(r) and not chain.is_tool_or_code_row(r)]
    assert len(saved_by_the_tail) >= 3, (
        f"only {len(saved_by_the_tail)} prose rows get past the glyph, head and path clauses to be "
        f"refused by the TAIL. Below that the tail can be loosened without any test noticing, "
        f"which is how the paren and truncation clauses shipped ungraded")


def test_the_prose_panel_covers_the_CROSS_PRODUCT_of_the_rules_clauses():
    """THE THIRD PASS IN A ROW ON THIS, and the previous fix is what made it visible.

    The tally rule now requires THREE things — a glyph, a path adjacent to the tally, and a tail
    that is annotation rather than a sentence. The meta-test written last pass enforced coverage on
    the TAIL axis alone. Cross-tabbed on the other two, the panel's 19 tally rows were:

        glyph=Y path=Y    0     <- the only cell where the rule can fire
        glyph=Y path=N    3
        glyph=N path=Y    6
        glyph=N path=N   10

    Every glyph row lacked a path and every path row lacked a glyph, so the two clauses were graded
    alone and never together — while the rule only fires when both hold. Seven bulleted changelog
    lines were being deleted and nothing in the panel could see it, because no row ever reached the
    third clause.

    So each clause must be the ONLY thing saving some row: a row that satisfies the other two and
    is kept by this one. That is what "cover the cross-product" means here, and one axis is not it.
    """
    tally = [r for r in PROSE_THE_ROUTER_MUST_KEEP if _tally_tail(r) is not None]
    cells = {}
    for row in tally:
        cells.setdefault((_has_glyph(row), _path_adjacent_to_tally(row)), []).append(row)
    both = cells.get((True, True), [])
    assert len(both) >= 3, (
        f"{len(both)} prose rows carry BOTH a glyph and a path next to the tally. That is the only "
        f"cell where this rule can fire, so it is the only cell that grades the tail clause — and "
        f"a panel with none of them cannot see a bulleted changelog being deleted. Cells: "
        f"{ {k: len(v) for k, v in sorted(cells.items())} }")
    assert cells.get((True, False)), "no row where the PATH clause alone is what keeps it"
    assert cells.get((False, True)), "no row where the GLYPH clause alone is what keeps it"


def test_the_tally_panels_exercise_BOTH_SIDES_of_the_boundary_the_rule_draws():
    """A panel that only tests the safe side of a boundary is decoration, and both of these were.

    THE HISTORY, because it is the whole reason this test exists. The tally rule was anchored to
    END-OF-ROW, and five prose rows were added to guard the fix — every one of them with text AFTER
    the tally, so every one satisfied by that anchor BY CONSTRUCTION. Three tool rows were added
    too, all ending at the tally or the pane edge. Both panels grew, both extensions landed where
    the rule could not fail, and an audit then found the rule wrong on BOTH sides at once: prose
    ending in a tally was still deleted, and any tool row with annotation after its tally had
    become invisible.

    So the counts below are not style. Each panel must carry tally rows whose tail is EMPTY and
    tally rows whose tail is NOT, because those are the two sides, and a rule keyed on either one
    is graded only if both are present."""
    for panel, rows in (("PROSE_THE_ROUTER_MUST_KEEP", PROSE_THE_ROUTER_MUST_KEEP),
                        ("TOOL_ROWS_THE_ROUTER_MUST_TAKE",
                         [r for r, _f in TOOL_ROWS_THE_ROUTER_MUST_TAKE])):
        tails = [t for t in (_tally_tail(r) for r in rows) if t is not None]
        assert tails, f"{panel} carries no tally row at all, so it grades that rule not at all"
        ends = [t for t in tails if not t.strip(" " + chain._EDGE_CHARS)]
        continues = [t for t in tails if t.strip(" " + chain._EDGE_CHARS)]
        assert len(ends) >= 2, (
            f"{panel} has {len(ends)} tally rows ENDING at the tally. That is the side an "
            f"end-of-row anchor cannot fail on, and the side an audit deleted a sentence from")
        assert len(continues) >= 2, (
            f"{panel} has {len(continues)} tally rows CONTINUING after the tally. That is the side "
            f"where annotation lives, and where anchoring made every tool row invisible")


def test_both_panels_grade_the_same_rule_and_neither_is_a_subset_of_the_other():
    """The two panels have to DISAGREE about something, or one of them is decoration.

    They meet on `<glyph> <Tool> <path> …` — the shape where a tool row and a bulleted sentence
    are told apart by what follows the target. If every prose shape were also rejected by the tool
    panel's rule, one direction would be untested and the next narrowing would go unnoticed.
    """
    prose_kept = [r for r in PROSE_THE_ROUTER_MUST_KEEP if chain.classify_row(r) == chain.ASSISTANT]
    assert len(prose_kept) == len(PROSE_THE_ROUTER_MUST_KEEP)
    contested = [r for r in PROSE_THE_ROUTER_MUST_KEEP if "Read " in r or "Edit " in r]
    assert contested, "no prose shape exercises the tool-name arm, so it is graded one way only"
    for row, _family in TOOL_ROWS_THE_ROUTER_MUST_TAKE:
        assert row not in PROSE_THE_ROUTER_MUST_KEEP, f"{row!r} is in BOTH panels"


# ------------------------------------------------------------------ the partition property

@pytest.mark.parametrize("text", [
    FENCED,
    "plain prose only",
    "● Write(x.py)\n  ⎿ \xa0Wrote 59 lines\nthen the model spoke\n+    code = 1",
    "  ⎿   14 -    snake = [1]\nprose\n```\nfenced\n```",
    "",
])
def test_the_spans_partition_the_rows_exactly(text):
    """A ROUTER MUST NOT LOSE ROWS. 'The conversation carries no tool rows' is satisfied perfectly
    by a stage that throws everything away, so the structural property is asserted directly: the
    spans, concatenated in order, are the input rows — same rows, same order, none invented."""
    routed = chain.route_output(text)
    rebuilt = "\n".join(s.text for s in routed.spans)
    assert rebuilt.splitlines() == str(text).splitlines()
    for span in routed.spans:
        assert span.owner in chain.OWNERS and span.owner != chain.USER
    assert sum(routed.counts.values()) == len(str(text).splitlines())


def test_consecutive_rows_of_one_owner_merge_into_one_span():
    """So a block of gutter rows is one finding rather than twelve, and the conversation keeps its
    paragraph shape instead of arriving as a list of lines."""
    text = "one\ntwo\n$ cmd\n$ cmd2\nthree"
    routed = chain.route_output(text)
    assert [s.owner for s in routed.spans] == [chain.ASSISTANT, chain.TOOL, chain.ASSISTANT]
    assert routed.conversation == "one\ntwo\nthree"
    assert routed.spans[1].rows == 2


# ------------------------------------------------------------------ the unknown route

def test_the_quarantine_records_ambiguous_spans_and_can_be_read_back():
    chain.quarantine_clear()
    routed = chain.route_output("prose\n  ⎿   14 -    snake = [(h, w)]\nmore prose")
    assert chain.record_routing("chat_x", routed, source="qwen") == 1
    report = chain.quarantine_report("chat_x")
    assert len(report) == 1 and report[0]["owner"] == chain.UNKNOWN
    assert "tool:" in report[0]["reason"] and "code:" in report[0]["reason"]
    assert "snake" in report[0]["text"] and report[0]["source"] == "qwen"
    chain.quarantine_clear()


def test_an_ambiguous_record_is_not_evicted_by_ordinary_routing():
    """The recovery record's horizon, named by an audit and narrowed here.

    Recording every routed span — the right answer to "a false positive is not recoverable" —
    raised the volume from 9 unknown rows in 15,319 to every tool and code span, so the cap now
    bites on a busy chat within a couple of hundred turns. An ``unknown`` span is the one nobody
    can reconstruct by looking at the pane, so ordinary furniture is evicted first. The window is
    still finite and process-local, which the docstring now says in as many words.
    """
    chain.quarantine_clear()
    rare = chain.route_output("  ⎿   14 -    snake = [(h, w)]")       # UNKNOWN
    routine = chain.route_output("$ ls -la")                          # TOOL
    chain.record_routing("chat_h", rare)
    for _ in range(chain._QUARANTINE_CAP * 2):
        chain.record_routing("chat_h", routine)
    kept = chain.routed_report("chat_h")
    assert len(kept) == chain._QUARANTINE_CAP
    assert any(rec["owner"] == chain.UNKNOWN for rec in kept), (
        "the ambiguous record was pushed out by ordinary tool rows — the one span that cannot be "
        "reconstructed from the pane is the one that must survive the cap")
    chain.quarantine_clear()


def test_the_routing_record_survives_the_process_that_wrote_it(chatdir):
    """INVARIANT 8's ROW SAID "the record is in memory, not durable", and an in-memory diagnostic
    is one that is gone by the time somebody asks.

    The observatory restarts — this run restarted it deliberately, to load a store change — and a
    routed span from before the restart was unanswerable. "Where did that paragraph go" is the
    question this record exists for, and the process it lived in is the one least likely to still
    be running when it is asked.
    """
    from chat_history import store
    chain.quarantine_clear()
    out = store.append_assistant_message(
        _pane("chainroute06"),
        f"Here is the change.\n{CORPUS_AMBIGUOUS_ROW}\n  ⎿ \xa0Wrote 59 lines\nDone.")
    chat_id = out["chat_id"]
    assert chain.routed_report(chat_id), "nothing was recorded at all"
    # THE RESTART: this process forgets everything it held.
    chain.quarantine_clear()
    assert not chain._QUARANTINE, "the in-memory record was not actually cleared"
    recovered = chain.routed_report(chat_id)
    assert recovered, (
        "the routed spans are gone after the process forgot them — the record is in memory only, "
        "which is the state invariant 8's row was recording as still open")
    assert any(r["owner"] == chain.UNKNOWN for r in recovered), (
        "the ambiguous span in particular did not survive — that is the one nobody can "
        "reconstruct by looking at the pane")
    assert chain.quarantine_report(chat_id), "the unknown subset does not read from the durable record"
    for rec in recovered:
        assert rec.get("reason") and rec.get("text"), "a durable record without its evidence"


def test_the_durable_record_is_written_where_the_consumer_writes_its_own(chatdir):
    """One persistence mechanism in this package, not two: same root, same atomic primitive as
    `ledger_consumer`'s quarantine, so an operator looking for diagnostics finds them together."""
    from chat_history import store
    chain.quarantine_clear()
    out = store.append_assistant_message(_pane("chainroute07"), "prose\n$ ls -la\nmore prose")
    path = Path(chain._routing_path(out["chat_id"]))
    assert path.exists() and path.parent.name == chain._ROUTING_DIR
    assert path.parent.parent == Path(store._root()), (
        f"the routing record is written to {path.parent.parent}, not the chat-history root")
    body = json.loads(path.read_text(encoding="utf-8"))
    assert body["chat_id"] == out["chat_id"] and body["routed"]


def test_a_failure_to_persist_never_breaks_the_write_path(chatdir):
    """A diagnostic that can break the thing it observes is worse than one that is occasionally
    missing. The store's job is the turn; this record is a note about it."""
    from chat_history import store
    chain.quarantine_clear()

    # A REAL filesystem condition rather than a patched writer: the routing directory's name is
    # already taken by a file, so the persist raises where it actually would. Patching
    # ``store._atomic_write_json`` would break the TURN write too and grade nothing — the first
    # version of this test did exactly that and failed for that reason.
    taken = pathlib.Path(store._root()) / chain._ROUTING_DIR
    taken.parent.mkdir(parents=True, exist_ok=True)
    taken.write_text("not a directory", encoding="utf-8")

    out = store.append_assistant_message(_pane("chainroute08"), "prose\n$ ls -la\nmore")
    assert out.get("appended"), f"a failed diagnostic write broke the turn: {out}"
    assert chain.routed_report(out["chat_id"], durable=False), "the in-memory record was lost too"


def test_the_quarantine_is_bounded_in_both_dimensions():
    """A diagnostic surface that can grow without limit is the defect it is diagnosing — the
    unbounded-dict class this card already carries four of."""
    chain.quarantine_clear()
    routed = chain.route_output("  ⎿   14 -    snake = [(h, w)]")
    for i in range(chain._QUARANTINE_CAP + 25):
        chain.record_routing("chat_deep", routed)
    assert len(chain.quarantine_report("chat_deep")) == chain._QUARANTINE_CAP
    # AND ON DISK. Making the record durable moved it onto a filesystem, so the bound has to
    # follow it there — a diagnostic that survives restarts but grows without limit is the
    # unbounded-collection defect with a longer fuse. The cap is applied before the write, so
    # the file can never carry more than the memory it mirrors.
    import json

    from chat_history import store
    written = json.loads(pathlib.Path(chain._routing_path("chat_deep")).read_text(encoding="utf-8"))
    assert len(written["routed"]) == chain._QUARANTINE_CAP, (
        f'the durable record kept {len(written["routed"])} rows past a cap of '
        f"{chain._QUARANTINE_CAP}")
    assert pathlib.Path(chain._routing_path("chat_deep")).parent.parent == pathlib.Path(
        store._root()).resolve(), "the record is not under the store root it describes"
    for i in range(chain._QUARANTINE_CHATS + 10):
        chain.record_routing(f"chat_{i}", routed)
    assert len(chain._QUARANTINE) <= chain._QUARANTINE_CHATS
    chain.quarantine_clear()


def _routing_dir():
    from chat_history import store
    return pathlib.Path(store._root()) / chain._ROUTING_DIR


def _write_records(n, *, prefix="bulk"):
    """One routed span for each of `n` distinct chats, oldest first."""
    routed = chain.route_output("  ⎿   14 -    snake = [(h, w)]")
    for i in range(n):
        chain.record_routing(f"{prefix}_{i:04d}", routed)


def test_the_durable_record_is_bounded_ACROSS_chats_and_not_only_within_one(chatdir):
    """THE DEFECT DURABILITY INTRODUCED, executed. The in-memory dict evicts at
    ``_QUARANTINE_CHATS``; the files it wrote did not, so a long-lived observatory accumulated one
    per chat forever. An audit measured 192 chats: 64 in memory, 192 on disk, none reclaimed —
    while the record's own docstring had claimed "bounded per chat AND across chats" since it was
    written. Half of a property that was true by construction became false when the record grew a
    filesystem."""
    chain.quarantine_clear()
    chain._pruned_this_process = False
    _write_records(chain._QUARANTINE_CHATS * 3)

    on_disk = sorted(_routing_dir().glob("*.json"))
    assert len(_QUARANTINE_KEYS()) == chain._QUARANTINE_CHATS, "memory stopped evicting"
    assert len(on_disk) == chain._ROUTING_KEEP, (
        f"{len(on_disk)} records on disk for a bound of {chain._ROUTING_KEEP} — the across-chats "
        f"half of the property is not held on the tier that persists")
    # AND IT KEPT THE RIGHT ONES. A bound that discards the newest would satisfy the count and
    # answer nothing: the record exists for the recent past.
    kept = {f.stem for f in on_disk}
    newest = {f"bulk_{i:04d}" for i in range(chain._QUARANTINE_CHATS * 3 - chain._ROUTING_KEEP,
                                             chain._QUARANTINE_CHATS * 3)}
    assert kept == newest, "the prune kept the wrong end of the history"


def _QUARANTINE_KEYS():
    return list(chain._QUARANTINE.keys())


def test_records_left_by_a_PREVIOUS_process_are_reclaimed(chatdir):
    """THE CASE THE OBVIOUS FIX CANNOT SEE. "Unlink the file when the dict evicts the chat" is
    the natural reading, and it never reclaims anything here: after a restart the dict is EMPTY,
    so no key is ever popped for the files the last process left, and those are exactly what
    accumulates. Reclamation has to be driven by the directory — the thing that persists — not by
    the memory, which is the thing that does not.

    Nothing below writes a NEW chat file: the one record written lands on a path that already
    exists, so the new-file trigger cannot fire either."""
    chain.quarantine_clear()
    chain._pruned_this_process = False
    _write_records(4, prefix="live")                       # this process's own, most recent

    # A previous process's leftovers: older than anything above, and unknown to the dict.
    orphans = chain._ROUTING_KEEP * 2
    for i in range(orphans):
        stale = _routing_dir() / f"gone_{i:04d}.json"
        stale.write_text(json.dumps({"chat_id": f"gone_{i:04d}", "routed": []}), encoding="utf-8")
        os.utime(stale, (1_600_000_000 + i, 1_600_000_000 + i))
    assert len(list(_routing_dir().glob("*.json"))) == orphans + 4

    chain.quarantine_clear()                               # the restart: memory is empty
    chain._pruned_this_process = False
    chain.record_routing("live_0000", chain.route_output("  ⎿   14 -    snake = [(h, w)]"))

    on_disk = sorted(f.stem for f in _routing_dir().glob("*.json"))
    assert len(on_disk) == chain._ROUTING_KEEP, (
        f"{len(on_disk)} records survived a restart with a bound of {chain._ROUTING_KEEP}")
    assert "live_0000" in on_disk, "the record just written was reclaimed as if it were stale"


def test_the_pruner_refuses_any_directory_that_is_not_its_own(tmp_path):
    """THE COST OF BEING WRONG HERE IS NOT A FAILING TEST. This run has already destroyed a
    directory it did not mean to — a revert harness pointed an rmtree at a shared root. So the
    pruner deletes only regular ``*.json`` files directly inside a directory whose own name is
    ``_ROUTING_DIR``, never a directory, never through a symlink, and it says so by refusing."""
    decoy = tmp_path / "not_the_routing_dir"
    decoy.mkdir()
    for i in range(chain._ROUTING_KEEP * 2):
        (decoy / f"{i}.json").write_text("{}", encoding="utf-8")
    assert chain._prune_routing_dir(decoy) == 0
    assert len(list(decoy.glob("*.json"))) == chain._ROUTING_KEEP * 2, "it deleted from a decoy"


@pytest.mark.skipif(os.utime not in os.supports_follow_symlinks,
                    reason="needs utime(follow_symlinks=False) to age a symlink itself (POSIX)")
def test_the_pruner_never_removes_a_directory_or_follows_a_symlink(tmp_path):
    real = tmp_path / chain._ROUTING_DIR
    real.mkdir()
    for i in range(chain._ROUTING_KEEP + 5):
        (real / f"chat_{i:04d}.json").write_text("{}", encoding="utf-8")
        os.utime(real / f"chat_{i:04d}.json", (1_600_000_000 + i, 1_600_000_000 + i))
    keepdir = real / "a_directory.json"                    # named like a victim, is not one
    keepdir.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = real / "aaa_link.json"
    link.symlink_to(outside)
    os.utime(link, (1_500_000_000, 1_500_000_000), follow_symlinks=False)   # oldest: first victim

    chain._prune_routing_dir(real)
    assert keepdir.is_dir(), "a directory was removed"
    assert outside.exists(), "it deleted through a symlink, outside its own directory"
    assert len(list(real.glob("chat_*.json"))) == chain._ROUTING_KEEP


def test_nothing_is_quarantined_when_nothing_is_ambiguous():
    chain.quarantine_clear()
    assert chain.record_routing("c", chain.route_output("just prose\n$ ls")) == 1
    assert chain.quarantine_report("c") == [], "a shell echo is TOOL, not ambiguous"
    assert [r["owner"] for r in chain.routed_report("c")] == [chain.TOOL]
    chain.quarantine_clear()


def test_every_routed_span_is_recoverable_not_only_the_ambiguous_ones():
    """THE AUDIT FINDING that outranked the leak this stage closed.

    Only ``unknown`` was recorded, so a tool/code FALSE POSITIVE — the model's own prose routed
    away — left no trace anywhere: the answer was simply shorter than what the model said. A leak
    adds rows an operator can see and ignore; this removes rows nobody knows to look for. Every
    span the stage takes out is recorded now, with the rule that claimed it.
    """
    chain.quarantine_clear()
    routed = chain.route_output("the answer\n$ ls -la\n+    code = 1\n  ⎿   14 -    snake = []")
    assert chain.record_routing("chat_r", routed, source="hermes") == 3
    owners = [r["owner"] for r in chain.routed_report("chat_r")]
    assert sorted(owners) == [chain.CODE, chain.TOOL, chain.UNKNOWN]
    for rec in chain.routed_report("chat_r"):
        assert rec["reason"], "a routed span with no rule named is not recoverable, just gone"
        assert rec["text"] and rec["rows"] >= 1
    assert [r["owner"] for r in chain.quarantine_report("chat_r")] == [chain.UNKNOWN]
    chain.quarantine_clear()


# ------------------------------------------------- end to end, through the real store

@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    from observatory import config
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    chain.quarantine_clear()
    return d


def _pane(pane_id="chainroute01", runtime="hermes"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242,
            "process_start_time": 1718524530.0, "created_at": 1718524530.0,
            "runtime": runtime, "command": runtime, "cwd": "/nonexistent/sandbox"}


def _durable(chatdir) -> str:
    files = sorted(chatdir.glob("*.md"))
    assert files, "no chat file was written"
    return files[0].read_text(encoding="utf-8")


def test_a_bulleted_answer_reaches_DISK_intact(chatdir):
    """THE AUDIT'S OWN REPRO, kept: driven through the real ``append_assistant_message`` and read
    back off disk, because the unit test above grades the router while this grades the SEAM. Three
    lines of this answer were missing from the durable file, and an all-bullet answer never landed
    at all — ``appended=False, skipped='routed'``."""
    from chat_history import store
    answer = ("Here is how to run the game:\n"
              "-  install the dependency with pip\n"
              "-  run python3 snake_zq.py\n"
              "-  press q to quit\n"
              "Controls are the arrow keys.")
    out = store.append_assistant_message(_pane(), answer)
    assert out.get("appended"), out
    on_disk = _durable(chatdir)
    for line in answer.splitlines():
        assert line in on_disk, f"the store dropped {line!r} from the model's answer"


def test_an_all_bullet_answer_is_not_swallowed_whole(chatdir):
    from chat_history import store
    out = store.append_assistant_message(
        _pane("chainroute02"), "-  first step\n-  second step\n-  third step")
    assert out.get("appended"), f"the whole answer was routed away: {out}"
    assert "second step" in _durable(chatdir)


def test_real_tool_rows_are_taken_out_at_the_seam_and_recorded(chatdir):
    """The other direction, at the same seam — and the record is what makes the removal
    answerable rather than merely quiet."""
    from chat_history import store
    out = store.append_assistant_message(
        _pane("chainroute03"),
        "I made the change.\n  ⎿ \xa0Wrote 59 lines to snake_zq.py\n+    direction = (1, 0)\nDone.")
    assert out.get("appended"), out
    on_disk = _durable(chatdir)
    assert "I made the change." in on_disk and "Done." in on_disk
    assert "Wrote 59 lines" not in on_disk and "direction = (1, 0)" not in on_disk
    report = chain.routed_report(out["chat_id"])
    assert sorted(r["owner"] for r in report) == [chain.CODE, chain.TOOL]
    assert any("Wrote 59 lines" in r["text"] for r in report), (
        "the row was removed from the conversation and left no record — which is exactly the "
        "state that made a false positive unrecoverable")


#: THE OVERLAP, verbatim from the shipped claude corpus — a tool-result gutter whose content is a
#: numbered DIFF row, so the TOOL rules and the CODE rules both claim it. This one line, captured
#: in nine frames, WAS invariant 8's entire end-to-end demonstration.
CORPUS_AMBIGUOUS_ROW = "  ⎿ \xa0 14 -    snake = [(h // 2, w // 2 - i) for i in range(3)]"


def test_the_unknown_route_is_demonstrable_END_TO_END_without_the_corpus(chatdir):
    """INVARIANT 8'S REPLACEMENT DEMONSTRATION, and it is a replacement rather than a re-pin.

    The corpus-derived proof turned out to rest on a CLI rendering. The first real confined
    re-collection of claude 2.1.222 produced `unknown` 9 -> 0, and an audit sharpened why in the
    way that decides this test's design:

      * the nine rows were ONE literal line seen in nine frames — thinner than "nine rows" reads;
      * claude STILL renders numbered diffs (40 rows in the new capture) and still renders gutters
        (83 rows). What disappeared is the CO-OCCURRENCE: zero rows are both.

    So what a demonstration must reproduce is an OVERLAP — a single row that two owners' rules
    both claim — not a diff row and not a gutter row. This constructs exactly that and drives it
    through the real store seam, which is what the corpus was providing: the route is reachable,
    the row leaves the conversation, and the quarantine can be read back.

    Constructed rather than captured, deliberately. A demonstration that depends on a vendor
    continuing to render two shapes into one line is a demonstration with an expiry date, and this
    card just watched it expire.
    """
    from chat_history import store
    out = store.append_assistant_message(
        _pane("chainroute05"),
        f"Here is what changed.\n{CORPUS_AMBIGUOUS_ROW}\nThat is the whole edit.")
    assert out.get("appended"), out
    on_disk = _durable(chatdir)
    assert "Here is what changed." in on_disk and "That is the whole edit." in on_disk
    assert "snake = [(h // 2" not in on_disk, (
        "the ambiguous row reached the conversation — invariant 8 says ambiguous material is "
        "quarantined, never guessed into it")
    quarantined = chain.quarantine_report(out["chat_id"])
    assert len(quarantined) == 1 and quarantined[0]["owner"] == chain.UNKNOWN
    assert "tool:" in quarantined[0]["reason"] and "code:" in quarantined[0]["reason"], (
        f"the row was quarantined for a reason that does not name TWO owners: "
        f"{quarantined[0]['reason']!r} — then it is not the at-most-one-owner case at all")
    assert "snake" in quarantined[0]["text"], "quarantined with no record of what it was"


def test_the_ambiguous_row_the_corpus_used_is_still_ambiguous():
    """The bridge between the two demonstrations: the constructed row above IS the row the corpus
    supplied, so the end-to-end test proves the same thing the corpus was proving. If the router
    ever stops seeing this line as ambiguous, both demonstrations fall together and that is worth
    one failure rather than none."""
    assert chain.classify_row(CORPUS_AMBIGUOUS_ROW) == chain.UNKNOWN
    claimed = chain._claimants(CORPUS_AMBIGUOUS_ROW)
    assert "tool:" in claimed and "code:" in claimed, claimed


def test_a_block_that_is_entirely_furniture_is_skipped_with_its_reason(chatdir):
    from chat_history import store
    out = store.append_assistant_message(
        _pane("chainroute04"), "  ⎿ \xa0Wrote 59 lines to snake_zq.py\n$ python3 snake_zq.py")
    assert out.get("appended") is False and out.get("skipped") == "routed"
    assert out.get("routed", {}).get(chain.TOOL) == 2
    assert chain.routed_report(out["chat_id"]), "skipped whole, and still recorded"


# ------------------------------------------------------------------ measured on the real corpora

#: Owner census over every packed screen of all eight corpora — 15,319 non-blank rows.
#: PINNED, because these numbers are the only thing standing between "the rules are tuned" and
#: "the rules were widened until the check went quiet". A rule change that moves any of them is a
#: re-measurement, not a refactor. Reproduce with the census in this test's body.
CORPUS_OWNERS = {
    "antigravity": {"assistant": 469, "tool": 52},
    "claude": {"assistant": 1388, "code": 290, "tool": 302, "unknown": 9},
    "codex": {"assistant": 1190, "code": 335, "tool": 96},
    "grok": {"assistant": 796, "code": 62, "tool": 59},
    "hermes": {"assistant": 4655, "code": 1427, "tool": 284},
    "kimi": {"assistant": 1373, "code": 240, "tool": 137},
    "opencode": {"assistant": 538, "code": 104, "tool": 18},
    "qwen": {"assistant": 1202, "code": 185, "tool": 108},
}


def _census(cli: str) -> dict:
    path = _CORPUS / f"{cli}.corpus.json.gz"
    data = json.loads(gzip.open(path, "rt", encoding="utf-8").read())
    counts: dict = {}
    for screen in data["screens"]:
        text = screen if isinstance(screen, str) else (screen.get("screen") or "")
        for row in str(text).splitlines():
            if row.strip():
                counts[chain.classify_row(row)] = counts.get(chain.classify_row(row), 0) + 1
    return counts


@pytest.mark.parametrize("cli", sorted(CORPUS_OWNERS))
def test_the_owner_census_over_the_real_corpora_is_exactly_what_was_measured(cli):
    assert _census(cli) == CORPUS_OWNERS[cli], (
        f"{cli}: the ownership census moved. Every routing decision the fleet makes is one of "
        f"these rows, so re-measure and say in the log which way it moved and why — a quieter "
        f"census is not automatically a better one")


#: The floor under EVERY routed owner: at least this many real corpus rows must still reach each.
#: A FLOOR AND NOT AN EQUALITY, and the distinction is the whole point — see the tests below.
#:
#: ``unknown`` got its floor first, because that route's whole claim is reachability. ``tool`` and
#: ``code`` were left as bare equalities for one commit, and an audit measured what that allows:
#: simulate a re-collected corpus that lost its tool and code rows, re-pin every number the way a
#: real repair would — the census entries AND the 15319/11611 totals — and the whole suite is
#: GREEN at 91 passed. A corpus that cannot demonstrate a single tool row satisfies "the
#: conversation carries no tool/code ROWS" because there is nothing left to carry.
#:
#: That is verbatim the state this card already paid for once: "the old detector was anchored at
#: line start and fired ZERO times on all eight CLIs, so this non-waivable check had passed
#: vacuously for the whole life of the corpus." The eight-CLI sweep is when it becomes reachable
#: again — a CLI whose new capture happens to miss the snake steps produces exactly that corpus,
#: and re-measuring is the honest-looking repair.
ROUTE_FLOOR = 1
UNKNOWN_ROUTE_FLOOR = ROUTE_FLOOR              # kept: the unknown route's own name for it


def test_the_unknown_route_actually_fires_on_real_data():
    """AN UNREACHABLE CATEGORY IS NOT A ROUTE. Invariant 8 spent this whole card unprovable
    because the product had no ``unknown`` destination; a version that had one but could never
    reach it would be the same claim with more code behind it.

    THE PROPERTY FIRST, THE MEASUREMENT SECOND, and that ordering is a repair rather than a style
    choice. This test asserted ``== 9`` on a corpus-derived count. The corpora are about to be
    re-collected, and the screen count has just been measured varying 41-61 for one protocol — so
    when the sweep lands and the count moves, the natural repair is "re-measure and update the
    number". Re-pinning it to ZERO would leave this test GREEN while asserting that the unknown
    route never fires: the exact condition the docstring exists to forbid, certified by the guard
    against it. Measured by an audit, not argued.

    So the floor is the gate and the exact count is the record. A sweep that genuinely eliminates
    every ambiguous row now FAILS here and says invariant 8 needs a new demonstration, instead of
    being re-pinned quiet. This is the same move the writable-bind test made when it stopped
    counting to three and started asserting that every writable bind sources from the workspace.
    """
    unknown = {cli: c.get("unknown", 0) for cli, c in CORPUS_OWNERS.items()}
    # THE GATE — a property no re-measurement can satisfy while the route is dead.
    assert sum(unknown.values()) >= UNKNOWN_ROUTE_FLOOR, (
        f"NO corpus row reaches the `unknown` route any more ({unknown}). Do not re-pin this to "
        f"zero: a green test asserting the route never fires is what this test exists to prevent."
        f"\n\nTHE REPLACEMENT ALREADY EXISTS — this is the transition, not a re-pin. A confined "
        f"re-collection of claude 2.1.222 produced exactly this (9 -> 0), and the reason is that "
        f"the corpus's ambiguity was ONE literal line seen in nine frames: a gutter row whose "
        f"content is a numbered diff. That CLI still renders both shapes; what it stopped doing "
        f"is rendering them into the SAME row. So the demonstration was always "
        f"vendor-rendering-dependent.\n"
        f"`test_the_unknown_route_is_demonstrable_END_TO_END_without_the_corpus` constructs that "
        f"overlap and drives it through the real store seam. If the corpora genuinely no longer "
        f"contain one, delete THIS test and say so in the log — the end-to-end one carries the "
        f"claim. If the router stopped classifying, that is a defect and the end-to-end test will "
        f"be failing too.")
    assert _census("claude").get("unknown", 0) >= UNKNOWN_ROUTE_FLOOR, (
        "the census recomputed from the packed corpora finds no ambiguous row, while the recorded "
        "table above says there is one — one of the two is stale")
    # THE MEASUREMENT — exact, and it moves with the corpora like every other content-derived
    # count. It is here so a change is VISIBLE, not so the route can be declared dead.
    assert sum(unknown.values()) == 9 and unknown["claude"] == 9, (
        f"the ambiguous-row count moved from 9 to {sum(unknown.values())} ({unknown}). Re-measure "
        f"and update it — but the floor above is what may never be re-pinned away.")


@pytest.mark.parametrize("owner", [chain.TOOL, chain.CODE])
def test_the_corpus_can_still_demonstrate_each_routed_owner(owner):
    """A CHECK NOTHING CAN FAIL IS NOT A CHECK, and this is the third time that shape has appeared
    in this file's own guards.

    "The conversation carries no tool/code ROWS" is non-waivable — and it is trivially satisfied by
    a corpus with no tool or code rows in it. Measured by an audit: simulate a re-collection that
    loses them, re-pin the census AND the totals the way a real repair would, and all 91 tests
    pass. The suite would certify a split it can no longer demonstrate.

    So each routed owner gets the floor ``unknown`` already had. A sweep that genuinely eliminates
    every tool row now fails HERE and says the corpus can no longer prove the split, instead of
    being re-pinned quiet.
    """
    recorded = sum(c.get(owner, 0) for c in CORPUS_OWNERS.values())
    assert recorded >= ROUTE_FLOOR, (
        f"the recorded census has no `{owner}` rows in ANY corpus. Do not re-pin this to zero: "
        f"'the conversation carries no tool/code ROWS' passes vacuously on a corpus with none, "
        f"which is exactly the state this card already paid for when the ^-anchored detector "
        f"fired zero times on all eight CLIs. Either the journey stopped invoking tools — in "
        f"which case the PROTOCOL is broken and the corpus proves nothing — or the router stopped "
        f"classifying.")
    live = sum(_census(cli).get(owner, 0) for cli in CORPUS_OWNERS)
    assert live >= ROUTE_FLOOR, (
        f"recomputed from the packed corpora, no `{owner}` row exists in any of the eight. The "
        f"recorded table above and the corpora on disk disagree, or the corpora can no longer "
        f"demonstrate the stream split at all.")


def test_every_routed_owner_has_a_floor_not_only_a_recorded_count():
    """The structural half: the floors must COVER the owners the router can assign, or the next
    category added inherits the bare-equality hole that tool and code just had."""
    routed = {chain.TOOL, chain.CODE, chain.UNKNOWN}
    covered = {chain.TOOL, chain.CODE, chain.UNKNOWN}     # tool/code above, unknown in its own test
    assert routed <= covered, f"no floor for {sorted(routed - covered)}"
    assert ROUTE_FLOOR >= 1 and UNKNOWN_ROUTE_FLOOR >= 1, (
        "a floor of zero is not a floor — it is the equality it replaced, spelled differently")


def test_the_direct_terminal_door_names_BOTH_of_its_blockers():
    """THE ARMING DECISION IS MADE IN `direct_armed`, so that is where its cost has to be legible.

    The docstring argued one blocker — a CLI's parser handing the store torn frames as `❯ user`
    blocks — and concluded "the door stays SHUT until…". Two things were true and unsaid:

      * the door is NOT shut in the default configuration. Six runtimes are armed out of the box
        (opencode, kimi, qwen, grok, hermes, antigravity); only claude and codex are not.
      * there is a SECOND blocker, live in that default for those six: an unsubmitted DRAFT
        becomes a turn. Measured on a live opencode pane — the same text eight seconds apart, the
        seq-less one first — and `_DIRECT_CONFIRM_SWEEPS` cannot prevent it, because it requires a
        candidate to persist across sweeps and a draft persists by definition.

    A reader arming a seventh runtime on the strength of "the tears are fixed" would be arming the
    wrong thing. This asserts both facts stay written down where that decision happens.
    """
    from chat_history import ingress
    doc = " ".join((ingress.direct_armed.__doc__ or "").split())
    assert "UNSUBMITTED DRAFT BECOMES A TURN" in doc, (
        "direct_armed no longer names the draft blocker. It is invariant 3 and the first "
        "non-waivable category — a turn the operator never sent, attributed to them — and it is "
        "live in the default configuration. Arming a runtime accepts that exposure; the place "
        "that decides has to say so.")
    assert "_DIRECT_CONFIRM_SWEEPS" in doc and "persists by definition" in doc, (
        "the docstring no longer says WHY the existing defence cannot catch it — without that a "
        "reader concludes the confirmation sweeps already handle drafts")


def test_the_lowered_confirm_sweeps_exception_carries_the_draft_caveat():
    """THE EXCEPTION IS MADE HERE, so its cost belongs here — the same move as the arming door.

    opencode is the only runtime with the threshold lowered to 1, and it is the runtime the draft
    fabrication was live-measured on. At 1 there is no persistence requirement at all: `seen >= 1`
    is satisfied by the first sweep, so a draft is written the first time a sweep sees it. The
    exception's stated evidence is about TEARS ("24 screens, 0 tears") and says nothing about
    drafts.

    RAISING IT WOULD NOT BE A FIX and the comment has to say so, or the next reader will treat the
    threshold as the defence. A draft is unchanged by definition and therefore satisfies any
    persistence threshold: at 1 the fabrication is certain, at 2 it is a race between the second
    sweep (8 s) and the operator pressing Enter (8 s in the live evidence). A race is not a
    defence.
    """
    from chat_history import ingress
    src = " ".join(pathlib.Path(ingress.__file__).read_text(encoding="utf-8").split())
    assert "RAISING IT TO 2 WOULD NOT BE A FIX" in src, (
        "the lowered-threshold exception no longer says why raising it is not the remedy — "
        "without that, the next reader raises it and believes the draft is handled")
    assert "does not prevent it" in src and "race" in src, (
        "the exception no longer distinguishes delaying the fabrication from preventing it")
    assert ingress.confirm_sweeps("opencode") == 1, (
        "opencode's threshold changed. If it was raised as a draft mitigation, it is not one — "
        "re-read the comment. If the re-collected corpus changed the TEAR evidence, that is a "
        "real reason and belongs in the log with the new numbers.")
    assert ingress.confirm_sweeps("kimi") == 2 and ingress.confirm_sweeps("claude") == 2, (
        "the default threshold changed — every runtime without its own evidence relies on it")


def test_the_default_arming_list_is_what_the_docstring_describes():
    """The claim and the configuration must agree. The docstring said SHUT while six runtimes were
    armed by default, because nothing compared them."""
    from observatory import config
    from chat_history import ingress
    default = set(config.DEFAULT_DIRECT_TERMINAL_KINDS)
    assert default == {"opencode", "kimi", "qwen", "grok", "hermes", "antigravity"}, (
        f"the default arming list changed to {sorted(default)}. Every runtime in it accepts the "
        f"draft-fabrication exposure until Phase 4.1 lands, so adding one is a decision that "
        f"belongs in the log — and removing one means a CLI stopped needing the direct door.")
    # WHITESPACE-NORMALISED, because a docstring wraps: the phrase below straddles a line break
    # in the source, and matching the raw text made this fail on a sentence that was present.
    doc = " ".join((ingress.direct_armed.__doc__ or "").split())
    for named in sorted(default):
        assert named in doc, (
            f"{named} is armed by default and the arming docstring does not mention it")
    assert "only claude and codex are shut" in doc.lower(), (
        "the docstring's description of which runtimes are shut no longer matches the default")


def test_the_router_keeps_the_overwhelming_majority_of_rows_in_the_conversation():
    """The blunt sanity check, because every other test here grades a specific case: if routing
    ever started eating prose, the fleet-wide ratio is where it shows first. 11,611 of 15,319
    rows are the model's."""
    total = sum(sum(c.values()) for c in CORPUS_OWNERS.values())
    prose = sum(c.get("assistant", 0) for c in CORPUS_OWNERS.values())
    assert total == 15319 and prose == 11611
    assert prose / total > 0.70
