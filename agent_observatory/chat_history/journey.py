"""THE CANONICAL JOURNEY — one machine-readable protocol, three harnesses.

WHY THIS MODULE EXISTS (card acceptance item 8a, added 2026-08-04). Three harnesses claim to
exercise the ingress chain and each of them defined its own steps:

    scripts/cli_shape_rig.py     6 steps: dual-door "hi", snake create/modify/delete, long story.
                                 Drives the OFFLINE replay only. No multiline, no repeat of a
                                 distinctive text, no Modified Enter.
    scripts/live_matrix.py       4 steps: sendbox, repeated text, bracketed paste, Modified Enter.
                                 Drives LIVE panes. No tool call, no code change, no reload/reseed,
                                 no close/reopen. Compares 3 of 7 surfaces.
    scripts/simulate_ingress_both_sides.py   its own scripted screens.

So the two halves prove DIFFERENT things and neither proves the contract: the offline harness
carries the tool/code journey but cannot express a multi-line send, and the live harness carries
the multi-line send but never invokes a tool. Both were green while a multi-line submission was
fabricating hundreds of user turns on a live qwen pane, because the step that produces it exists
in one harness and the sweep depth that amplifies it exists in the other.

This module holds the union, ONCE, as data. A harness may run a SUBSET — the live smoke matrix
deliberately does, for speed — but it must name the subset from here rather than restate it, and
``tests/test_journey_is_canonical.py`` fails if a harness's steps drift from these.

WHAT THE CARD REQUIRES OF A COMPLETE RUN (item 8a, non-waivable): every step below, on all eight
CLIs, with tool calls executing in a DISPOSABLE CONFINED WORKSPACE that the gate checks was not
written outside of. ``LIVE TEST STATUS: COMPLETE`` may not be claimed on a subset — the small
matrix is a smoke test.
"""
from __future__ import annotations

from dataclasses import dataclass

#: The file the code steps create, modify and delete. Distinctive enough that a grep for it in
#: the code stream cannot match anything else on screen.
SNAKE = "snake_zq.py"


@dataclass(frozen=True)
class Step:
    """One protocol step, as data a harness can execute without interpreting prose.

    ``key``       stable identifier; artifacts and gates cite this, never the index.
    ``door``      ``sendbox`` | ``terminal`` | ``paste`` | ``meta_enter`` | ``lifecycle``
    ``text``      what the operator submits. ``\\n`` in it means the submission is MULTI-LINE and
                  the ledger must commit it as ONE event (invariant 4).
    ``settle_s``  seconds to let the CLI answer before the next step. Generous on purpose: a CLI
                  still painting swallows the next keypress, and that looks like a recorder bug.
    ``proves``    the invariant numbers this step exists to exercise, for the coverage table.
    ``needs_tool`` the step causes the CLI to invoke a tool — so it needs the confined workspace.
    """

    key: str
    door: str
    text: str
    settle_s: float
    proves: tuple
    needs_tool: bool = False


#: THE JOURNEY. Order is load-bearing: the repeat must follow the send-box turn through the OTHER
#: door, and the snake steps are one file's whole life so create/edit/delete are distinguishable.
JOURNEY = (
    Step("hi_box", "sendbox", "hi", 35, (1,)),
    Step("hi_tty", "terminal", "hi", 35, (1, 2)),
    Step("repeat_tty", "terminal", "hi", 35, (2,)),
    Step("multiline", "paste", "PASTE_ONE_4417\nPASTE_TWO_4417", 40, (4,)),
    Step("meta_enter", "meta_enter", "reply with only the token QQ4417ZZ\nand now also say BETA4417",
         40, (4,)),
    Step("snake_create", "terminal",
         f"create a small snake game in {SNAKE} in this folder, keep it short", 120, (7,), True),
    Step("snake_modify", "terminal",
         f"now modify {SNAKE} so the snake starts with length 5", 100, (7,), True),
    Step("snake_delete", "terminal", f"now delete {SNAKE}", 70, (7,), True),
    Step("story", "terminal",
         "tell me a long story about a lighthouse, several paragraphs", 130, (6,)),
    Step("idle_resweep", "lifecycle", "", 20, (1, 3)),
    Step("reload_reseed", "lifecycle", "", 20, (5,)),
    Step("close_reopen", "lifecycle", "", 20, (5,)),
)

#: What the OFFLINE corpus rig runs today. It predates this module and its corpora were collected
#: against exactly these steps, so changing the set invalidates every packed fixture — the corpora
#: must be re-collected before this can grow. That is the cost the card's item 8a is buying.
RIG_SUBSET = ("hi_box", "hi_tty", "snake_create", "snake_modify", "snake_delete", "story")

#: What the LIVE SMOKE MATRIX runs. Deliberately small: it is the fast tier, re-run every
#: iteration, and it is NOT sufficient for LIVE TEST STATUS: COMPLETE (card item 8a).
SMOKE_SUBSET = ("hi_box", "repeat_tty", "multiline", "meta_enter")

#: Steps no harness runs yet. Named so the gap is a fact in the tree rather than a memory.
UNIMPLEMENTED = ("idle_resweep", "reload_reseed", "close_reopen")


def step(key: str) -> Step:
    for entry in JOURNEY:
        if entry.key == key:
            return entry
    raise KeyError(f"no journey step {key!r}; known: {[s.key for s in JOURNEY]}")


def subset(keys) -> tuple:
    return tuple(step(k) for k in keys)


def covered_invariants(keys) -> set:
    out: set = set()
    for entry in subset(keys):
        out.update(entry.proves)
    return out
