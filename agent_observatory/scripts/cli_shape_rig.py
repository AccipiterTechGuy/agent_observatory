#!/usr/bin/env python3
"""cli_shape_rig.py — learn each agent CLI's on-screen SHAPE from a real corpus, then prove the
three history streams against it.

WHY. Every guard in this area has been calibrated against screens someone REMEMBERED, and the
CLIs repaint, wrap and tear in ways nobody transcribes by hand. Hand-made fixtures make a harness
that agrees with itself: `simulate_ingress_both_sides.py` reports 13/13 for nine runtimes while a
live claude pane at 122x43 archives the model's own sentences as things the operator typed. So the
rig is three separated stages, and only the middle one is allowed an opinion:

    collect   drive a REAL pane through one fixed protocol; keep every raw screen, verbatim
    analyse   classify what each CLI's own parser/extractors make of those screens — which rows
              are genuine submitted prompts, which are repaint TEARS, what reached the tool and
              code extractors. This is where a CLI's shape is discovered, from evidence.
    replay    feed the SAME corpus through the real archive sweep into the real three stores and
              grade the durable result.

THE PROTOCOL (identical for every CLI, so a difference is about the CLI):

    1. "hi"                     through the Observatory send route  -> observatory_sendbox
    2. "hi"                     typed straight into the PTY         -> direct_terminal
                                the SAME text through the OTHER door: the repeat case the card
                                requires to stay two turns, and the echo case that must not
                                become a third
    3. create a small snake game                                    -> write/create tool + code
    4. modify it                                                    -> edit tool + a second code entry
    5. delete it                                                    -> delete tool, and NO code entry
    6. "tell me a long story…"                                      -> a long streamed reply, the
                                                                       growing-prefix class

Steps 3-5 are one file's whole life, so every tool-call class a CLI can emit is exercised and the
code stream gets a create and an edit that must not be confused with each other.

ISOLATION. The three stores are redirected via ``OBSERVATORY_*_DIR`` before ``observatory.config``
is imported, so the live ``pane_logs/`` is never touched. The pane runs in a throwaway workspace,
is pinned to production geometry (122x43), and is closed with ptyd ``DELETE ?force=1`` — the
shared ptyd is NEVER restarted and no pane this rig did not create is touched.

Usage::

    python3 scripts/cli_shape_rig.py collect --cli codex [--corpus DIR]
    python3 scripts/cli_shape_rig.py analyse [--cli codex] [--corpus DIR]
    python3 scripts/cli_shape_rig.py replay  [--cli codex] [--corpus DIR]

``collect`` needs a live ptyd and a working model for that CLI; ``analyse`` and ``replay`` are
offline and re-runnable, which is the point — the corpus is the durable artifact and every later
guard is calibrated against it rather than against a memory of it.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List

_PKG_DIR = Path(__file__).resolve().parent.parent
if str(_PKG_DIR) not in sys.path:
    sys.path.insert(0, str(_PKG_DIR))

from chat_history import journey as _journey  # noqa: E402

#: Where ``collect`` writes and the other modes read by default. Derived from the package root —
#: the suite forbids a hardcoded home path (tests/test_no_hardcoded_home_paths.py), and rightly:
#: this rig has to run on whatever checkout it ships in.
DEFAULT_CORPUS = _PKG_DIR / "tests" / "fixtures" / "cli_corpus"

#: The file the snake steps create, modify and delete. Distinctive enough that a grep for it in
#: the code stream cannot match anything else on the screen.
SNAKE = _journey.SNAKE


# --------------------------------------------------------------- the stream-ownership canary
#
# THE DETECTOR IS THE PRODUCT'S. It used to be defined here, and a check that carries its own copy
# of the thing it checks measures the copy: this canary's previous incarnation tested four shapes
# anchored at ``^`` and fired ZERO times on all eight CLIs while 90 real tool/code rows sat in the
# conversation (qwen 52, hermes 29, claude 9), so the non-waivable stream-ownership check passed
# vacuously for the whole life of the corpus. The rules, the fold-boundary anchoring and both
# grading panels moved into ``chat_history/chain.py`` when the product grew a routing stage, and
# the canary now asks that stage the same question the store asks it.
#
# Keep asking it here anyway. The stage runs at the store's write seam, so this check is what
# proves the seam is actually reached from a real replay rather than only from a unit test.
from chat_history.chain import is_tool_or_code_row  # noqa: E402,F401


@dataclass(frozen=True)
class Step:
    key: str
    door: str                 # "sendbox" | "terminal"
    text: str
    settle_s: float


#: THE PROTOCOL IS NOT DEFINED HERE. `chat_history/journey.py` is the one canonical
#: machine-readable protocol behind this rig, the live matrix and the simulator (card item 8a) —
#: a harness that restates its steps is a second protocol wearing the first one's name, which is
#: how this rig came to carry the tool/code journey while the live driver carried the multi-line
#: send, and neither could see a defect that needs both.
#:
#: This is `journey.RIG_SUBSET`: the six steps every packed corpus was COLLECTED against. Growing
#: it invalidates all eight fixtures, so the set moves only when the corpora are re-collected.
#: `tests/test_journey_is_canonical.py` fails if these drift apart.
PROTOCOL = tuple(
    Step(s.key, "sendbox" if s.door == "sendbox" else "terminal", s.text, s.settle_s)
    for s in _journey.subset(_journey.RIG_SUBSET)
)

#: runtime -> (spawn runtime name, boot seconds). Boot is generous: a CLI still on its banner
#: swallows the first Enter, and that failure looks exactly like a parser defect later.
PROFILES = {
    "claude": ("claude", 14),
    "codex": ("codex", 14),
    "opencode": ("opencode", 20),
    "antigravity": ("antigravity", 20),
    "hermes": ("hermes", 14),
    "grok": ("grok", 14),
    "kimi": ("kimi", 16),
    "qwen": ("qwen", 16),
}

PARSER_ATTR = {
    "claude": "claude_transcript_mod", "codex": "codex_transcript_mod",
    "qwen": "qwen_transcript_mod", "grok": "grok_transcript_mod",
    "hermes": "hermes_transcript_mod", "kimi": "kimi_transcript_mod",
    "antigravity": "antigravity_transcript_mod", "opencode": "opencode_screen_mod",
    "wavefront": "wavefront_transcript_mod",
}


def _log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


#: Every ``observatory.config`` attribute this rig overrides. Listed once so it can put ALL of
#: them back: leaving even one behind points the next caller's stores at a deleted scratch dir or
#: pins its archive kinds to whichever CLI ran last. Not hypothetical — the ingress simulator had
#: exactly this bug and it broke a dozen unrelated tests before the suite caught it.
_CONFIG_KEYS = ("CHAT_HISTORY_DIR", "CODE_HISTORY_DIR", "TOOL_CALLS_DIR",
                "CHAT_HISTORY_ARCHIVE_KINDS", "CHAT_HISTORY_ASSISTANT_SOURCES",
                "CHAT_HISTORY_DIRECT_TERMINAL_KINDS",
                # `--no-consumer` flips this; leaving it False behind would silently kill the
                # ledger consumer for every test that runs after the rig in the same process.
                "CHAT_HISTORY_LEDGER_CONSUMER_ENABLED")


class _config_restored:
    """Put every config attribute (and the store's derived cache) back on the way out."""

    def __init__(self, config):
        self._config = config

    def __enter__(self):
        from observatory import actions
        self._saved = {k: getattr(self._config, k, None) for k in _CONFIG_KEYS}
        # The PTY WRITE too. ``replay`` stubs it so the send-box step can enter through the real
        # route without a terminal — and leaving that stub behind replaces the ONE write surface
        # for everything that runs afterwards (it broke every tests/test_terminals.py send test).
        # Third time this rig family has leaked a global; every one of them belongs here.
        from observatory import holo_terminal, ptyd_client
        self._actions = actions
        self._saved_send = actions.send_to_pane_by_id
        self._ptyd, self._holo = ptyd_client, holo_terminal
        self._saved_input = ptyd_client.input
        # The ledger READ route too, for the same reason: ``replay`` now stubs it so the real
        # ledger consumer has something to consume. Leaving it behind would make every later
        # caller read this replay's dead scratch ledger instead of the daemon.
        self._saved_input_log = ptyd_client.input_log
        self._saved_panes = holo_terminal.list_panes
        return self

    def __exit__(self, *exc):
        for key, value in self._saved.items():
            setattr(self._config, key, value)
        self._actions.send_to_pane_by_id = self._saved_send
        self._ptyd.input = self._saved_input
        self._ptyd.input_log = self._saved_input_log
        self._holo.list_panes = self._saved_panes
        from chat_history import store as chat_store
        from runtime import loops
        chat_store._DEDUP_CACHE.clear()
        loops._archive_watch.clear()
        return False


def _mods(scratch: Path):
    os.environ["OBSERVATORY_CHAT_HISTORY_DIR"] = str(scratch / "chat_history")
    os.environ["OBSERVATORY_CODE_HISTORY_DIR"] = str(scratch / "code_history")
    os.environ["OBSERVATORY_TOOL_CALLS_DIR"] = str(scratch / "tool_calls")
    os.environ["OBSERVATORY_RECORDER_DIR"] = str(scratch / "recordings")
    from types import SimpleNamespace

    from chat_history import ingress, ledger_consumer, store as chat_store
    from observatory import actions, config, history_extractors, holo_terminal, ptyd_client
    from runtime import loops
    return SimpleNamespace(config=config, actions=actions, holo=holo_terminal, ptyd=ptyd_client,
                           loops=loops, chat=chat_store, ingress=ingress,
                           consumer=ledger_consumer, extractors=history_extractors)


# ─────────────────────────────────────────────────────────────────────────────
# COLLECT — drive a real pane, keep every screen
# ─────────────────────────────────────────────────────────────────────────────

#: Screen text that means the CLI is NOT running the journey — it is sitting on a login, a
#: migration prompt, or its own error. Matched case-insensitively against the boot screen.
#:
#: THE COLLECTOR HAD NO READINESS GATE, and this is the trust-dialog defect one level up. That
#: function used to return True meaning "we sent Enter" rather than "the dialog is gone"; the
#: collection reported six steps because it SENT six, not because any landed. The sweep produced
#: three artifacts that read as data and were not:
#:   kimi         9 screens — `Error: [internal] EROFS` at startup (a sandbox defect, since fixed)
#:   antigravity 12 screens — a Google OAuth login flow, `oauth2: "invalid_grant"`
#:   grok         0 screens — never got past "Not signed in"
#: Three causes, one shape: nothing errored, and the only signal was a number nobody had a floor
#: for. A corpus collected from a login prompt is worse than no corpus, because every count
#: derived from it looks like a measurement.
_NOT_READY = (
    ("not signed in", "the CLI is not authenticated"),
    ("sign in to", "the CLI is not authenticated"),
    ("login method", "the CLI is asking how to log in"),
    ("please run /login", "the CLI is not authenticated"),
    ("login required", "the CLI is not authenticated"),
    ("auth.login_required", "the CLI is not authenticated"),
    ("accounts.google.com/o/oauth2", "the CLI is in an OAuth browser flow"),
    ("device-code", "the CLI wants a device-code login"),
    ("invalid_grant", "the CLI's stored credential was rejected"),
    ("token exchange failed", "the CLI's stored credential was rejected"),
    ("erofs", "the sandbox refused a write the CLI needs"),
    ("read-only file system", "the sandbox refused a write the CLI needs"),
    ("migrate from", "the CLI is showing a migration prompt"),
)


#: The POSITIVE floor, applied to what the run PRODUCED rather than to what it started from.
#:
#: WHY A LONGER _NOT_READY LIST IS THE WRONG FIX, and this run has established it twice — the
#: credential-name denylist and the blocker substring predicates both failed the same way and both
#: were repaired by adding the property instead of more patterns. An audit listed nine ordinary
#: not-ready states the list misses, two of which this codebase has already been bitten by (a
#: codex update menu ate a train run's auditor; a codex model picker has its own parser in
#: conveyor_engine). Rate limits and quota are the likeliest of all during a back-to-back
#: eight-CLI sweep. Three new causes in three attempts is not a rate that suggests completeness.
#:
#: THE OBVIOUS PROPERTY DOES NOT WORK, measured before choosing this one. "The journey's markers
#: appear in the capture" is what I checked BY HAND when I called kimi a bad capture — and against
#: the seven real captures it does not discriminate: blocked antigravity shows 5 of 6 step texts
#: and the snake filename, because the rig TYPES them and the pane echoes them on a login screen
#: as readily as on a prompt. That is the sent-versus-landed trap one more time, in the check
#: meant to catch it.
#:
#: WHAT DOES DISCRIMINATE is the journey's own guarantee: the snake steps make the CLI create,
#: modify and delete a file, so a capture that ran them contains TOOL rows. Measured across all
#: seven:
#:     claude 161 · codex 46 · hermes 538 · opencode 11 · qwen 12   — ran it
#:     antigravity 0 · kimi 0                                        — did not
#: Exactly discriminating, using the product's own detector, and it is the same property the
#: corpus floors assert one level up.
_JOURNEY_PROOF = "the snake steps produce tool rows; a capture with none did not run the journey"


#: How far past the pane width a single ring line may run before the capture has stopped being
#: line-structured. NOT a guess — read off the seven real captures of 2026-08-06, longest line in
#: each, at 122 columns:
#:     claude 122 · qwen 122 · antigravity 121 · kimi 125 · hermes 740 · codex 925
#:     opencode 163,969
#: Six sit between 1.0x and 7.6x the width; opencode sits at 1,344x. Anything in between would be
#: news, so the bar is set at 16x — past every observed legitimate value by a factor of two, and
#: below the one real failure by eighty.
_RING_LINE_SLACK = 16


def _cols_of(manifest) -> int:
    """The pane width this run actually used, from the recorded geometry ("122x43")."""
    try:
        return int(str(manifest.get("geometry") or "").split("x")[0])
    except (TypeError, ValueError):
        return 0


def _merged_ring_shape(steps) -> dict:
    """One shape for the whole run: totals, and the WORST single line any step produced.

    Summing and then dividing would let five healthy steps hide one that carried no newline —
    an average is exactly the wrong statistic for "did this ever happen".
    """
    shapes = [st.get("ring") for st in (steps or ()) if st.get("ring")]
    if not shapes:
        return {}
    return {"bytes": sum(sh.get("bytes", 0) for sh in shapes),
            "lines": sum(sh.get("lines", 0) for sh in shapes),
            "max_line": max(sh.get("max_line", 0) for sh in shapes)}


def _ring_shape(ring: str, cols: int = 0) -> dict:
    """Bytes, lines and longest line of a ring capture, plus whether it is line-structured."""
    rows = str(ring).split("\n")
    shape = {"bytes": len(ring), "lines": len(rows),
             "max_line": max((len(r) for r in rows), default=0)}
    shape["structured"] = not _unstructured_ring_reason(shape, cols)
    return shape


def _unstructured_ring_reason(shape, cols: int = 0) -> str:
    """Why this ring cannot be read as lines, or "" if it can.

    WHY THIS EXISTS. An audit measured the ring captures the sweep writes and found opencode's at
    342,727 bytes across six files with ZERO newlines — one line per capture, 163,969 characters
    at the longest. Six of seven CLIs are properly line-structured; opencode is not, and nothing
    noticed, because every gate in this file grades the SCREENS. opencode cleared readiness, the
    tool-row floor, the per-step ring evidence and the late-span check while producing a ring
    artifact no line-based reader can use.

    The cause is not the stripper and cannot be fixed there: ``render=strip`` preserves \t, \n
    and \r, so a stripped capture with no newlines is a stream that never had any. opencode
    paints with cursor motion alone. What can be fixed is the silence — two open items land on
    exactly this data (the deferred production-scrollback counts, and card 8a's "commit the
    fixture"), and both would have been built on 342 KB of one line.

    A capture with no lines is not a capture, the same shape as "9 screens is not a collection".
    """
    if not shape.get("bytes"):
        return ""                                   # empty is a different complaint, not this one
    width = int(cols) or 80
    if shape.get("lines", 0) <= 1 and shape["bytes"] > width:
        return (f"the ring is ONE line of {shape['bytes']} bytes — the PTY stream carried no "
                f"newline at all, so nothing downstream can read it as lines")
    if shape.get("max_line", 0) > _RING_LINE_SLACK * width:
        return (f"the ring's longest line is {shape['max_line']} chars at {width} columns "
                f"({shape['max_line'] // width}x the pane width) — it is not line-structured")
    return ""


#: WHAT MAKES A NON-ADJACENT PAIR EVIDENCE. Two different things are evidence that a section is
#: the same reply captured twice, and conflating them was the first version of this:
#:   * ADJACENCY. A partial immediately followed by its completion. This is what the old
#:     neighbours-only formula ran on, and across every corpus it never produced a false one, so
#:     it keeps NO bar at all — anything else deletes detection power that already works.
#:   * For pairs that are NOT neighbours, the earlier section has to be a substantial part of the
#:     later one. Reach without that is a coincidence generator, measured the moment the
#:     comparison was widened: claude's section 15 is the literal text "13", which prefixes an
#:     unrelated section four places later.
#:
#: THE FULL POPULATION, and it took an audit to complete it. My first bar was a length of 24 read
#: off the eight offline corpora, justified with "the live qwen evidence is whole replies". That
#: was an ASSUMPTION about a fixture that is committed in this repo, and running the formula over
#: it says the opposite — the live non-adjacent pairs are short probe-token replies, so the bar
#: removed exactly the pairs the evidence was committed to show:
#:     prefix   ratio   adjacent?  what it is
#:        2      1.8%   no         claude "13" prefixing an unrelated section — COINCIDENCE
#:       10       26%   no         qwen "︎ PC7781XX" -> +"\nand now also say BETA4417"   REAL
#:       18       51%   no         qwen "︎ REPEAT_qwen_4417" -> +"\nPASTE_TWO_4417"      REAL
#:        8       12%   yes        the sabotage replay's "Deleted." — REAL, and exempt anyway
#:       42       28%   yes        kimi assistant[4]/[5]                                  REAL
#:      150       35%   yes        kimi assistant[2]/[3]                                  REAL
#:
#: ON LENGTH the real evidence starts at 10 and the coincidence tops out at 2 — a bar has to live
#: in a window of eight characters, which is a knife edge. ON RATIO the same population separates
#: 1.8% from 26%, a factor of fourteen, and the ratio is also what the claim actually MEANS: the
#: earlier section is a substantial part of the later one, i.e. the same reply at an earlier
#: growth stage. So the ratio is the primary test.
#:
#: The absolute length is kept as an ALTERNATIVE, not an additional condition, because ratio alone
#: has its own blind spot: an early tear of a very long reply (30 characters of 4,000) is a real
#: growth with a tiny ratio. Either signal suffices.
_MIN_NON_ADJACENT_RATIO = 0.10
_MIN_NON_ADJACENT_PREFIX = 24


def _capture_model(cur, **kw) -> str:
    """What the replay answers a ``holo_terminal.capture`` call with. BLIND to ``scrollback``.

    A named function rather than an inline lambda for one reason: the record of what wiring this
    would cost (``SCROLLBACK_WIRING_COST``) had hand-entered numbers that nothing re-derived, and
    they were wrong twice in three days. With the model behind a name, a test can substitute the
    scrollback-honouring one, replay a corpus, and diff — so the record is measured by the suite
    instead of by whoever last read the output. It is the ONLY seam; the default is unchanged.
    """
    return cur["screen"]


def _scrollback_capture_model(cur, **kw) -> str:
    """The model production actually implies: any non-None ``scrollback`` selects the strip
    render, which is the WHOLE ring — not ``N`` rows of it. Not wired in; used to measure.

    ``is not None``, deliberately, and it is the whole point of the function: ``capture`` never
    reads the value, so ``0`` selects the ring exactly like ``400``. Modelling it as a row budget
    is what made an earlier measurement invent one CLI's failures and sextuple another's.
    """
    if kw.get("scrollback", None) is None:
        return cur["screen"]
    return "\n".join(cur["history"])


def _growing_prefix_pairs(texts, *, min_prefix: int = _MIN_NON_ADJACENT_PREFIX,
                          min_ratio: float = _MIN_NON_ADJACENT_RATIO) -> list:
    """Every ordered pair ``i < j`` where a later assistant section is a strict growth of an
    earlier one. Returns the pairs, not a count, so a caller can say WHICH.

    WHY ALL PAIRS AND NOT JUST NEIGHBOURS. This compared ``asst[i]`` with ``asst[i-1]`` only, and
    the narrowness was recorded as a named blocker on the qwen finding — "a non-adjacent
    growing-prefix pair is invisible to it however deep the capture goes". The live measurement is
    what makes that concrete rather than theoretical: across five completed qwen journeys the
    ADJACENT count was 2 every time while all-pairs ran 2 to 4, so on three of the five runs the
    adjacent-only formula saw two thirds of the defect at best and on one run it saw half. A
    partial and its completion do not have to be neighbours — anything the pane paints in between
    (a tool row, a second section) separates them, and how many of those a run produces is timing.

    AND WHY IT IS NOT A BARE ``startswith``. All pairs plus short sections is a coincidence
    generator: the first thing this found was claude's section 15, the literal text "13",
    prefixing an unrelated section four places later. What separates "the same reply, twice" from
    "two replies that begin with the same characters" is applied to NON-ADJACENT pairs only, so
    nothing the neighbours-only formula caught is lost — see ``_MIN_NON_ADJACENT_RATIO`` for the
    measured population both halves were read off.

    COST, stated because this file has already paid for one O(n^3): the comparison is O(n^2)
    ``startswith`` over assistant SECTIONS, of which a corpus replay has tens. The length filter
    is not an optimisation for its own sake — a growth is strictly longer, so pairs that cannot
    match are rejected on an integer rather than a string scan.
    """
    out = []
    for i, first in enumerate(texts):
        # Neighbours are compared whatever their shape — that is the old formula, kept exactly.
        # Everything below applies only to the reach this function adds.
        long_enough = len(first) >= min_prefix
        for j in range(i + 1, len(texts)):
            later = texts[j]
            if not (len(later) > len(first) and later.startswith(first)):
                continue
            if j > i + 1 and not (long_enough or len(first) >= min_ratio * len(later)):
                continue
            out.append((i, j))
    return out


def _no_journey_reason(screens, steps=()) -> str:
    """Why this capture is not a journey, or "" if it is one. Runs AFTER the protocol.

    TWO CHECKS, because they fail differently and the first one alone OVERCLAIMED. "At least one
    tool row somewhere in the capture" is roughly step one of six: an audit measured where the
    first tool row actually arrives — claude 10% in, codex 17%, hermes 22%, opencode 53%, qwen 60%
    — and truncating each capture one screen past it left EVERY ONE passing. A rate limit, a crash
    or a token expiry after `hi_box` would produce a six-screen corpus that cleared the gate and
    read as data, which is the failure this was built to stop, moved later in the run.

    So the per-STEP evidence is asserted, and it was already being computed and written to the
    manifest without anything reading it. `text_in_ring` is the discriminating one — measured
    across all seven real captures:
        claude 6/6 · codex 6/6 · hermes 6/6 · opencode 6/6 · qwen 6/6   ran it
        antigravity 2/6 · kimi 5/6                                      did not
    (The screen span grows for every step in all seven, blocked or not, so "the capture advanced"
    is not a signal — the text reaching the ring is.)
    """
    from chat_history import chain                                      # noqa: PLC0415
    rows = [r for sc in screens for r in str(sc).splitlines() if r.strip()]
    if not rows:
        return "the capture is empty — nothing was recorded at all"
    silent = [st.get("key") for st in (steps or ()) if not st.get("text_in_ring")]
    if silent:
        return (f"{len(silent)} of {len(steps)} steps never reached the pane's ring buffer "
                f"({', '.join(map(str, silent))}) — the CLI was not receiving the journey")
    tool = sum(1 for r in rows if chain.classify_row(r) == chain.TOOL)
    if not tool:
        return (f"the capture contains NO tool row across {len(screens)} screens — "
                f"{_JOURNEY_PROOF}")
    # AND THE TOOL ACTIVITY MUST REACH THE END OF THE JOURNEY. The two checks above catch "never
    # received it" and "received it and produced nothing at all" — three for three on what this
    # sweep actually met — and an audit measured the case they miss: a CLI that completes
    # snake_create then STALLS while the loop keeps sending. `text_in_ring` reports True for every
    # step because a terminal echoes typed text whether or not the CLI acts on it, and tool rows
    # exist from the step that did run. Truncating each real capture one screen past its first
    # tool row passes BOTH: claude 6/50, codex 7/36, hermes 41/182, opencode 11/20, qwen 28/46.
    #
    # THE AUDIT'S PROPOSED PROPERTY DOES NOT WORK and that was measured, not argued: the last
    # step's span is recorded as ending at the capture's end, so "the last step reaches the end"
    # is true by construction — for the blocked captures too. A check that cannot fail.
    # What discriminates is tool activity inside the span of the LAST TWO steps:
    #     claude 99 · codex 8 · hermes 238 · opencode 9 · qwen 9    ran to the end
    #     antigravity 0 · kimi 0                                     did not
    #     every one of the five truncations                          0
    # Not per-step — capture timing pushes a step's first tool row into the next step's span, so
    # opencode and qwen legitimately have 0 in snake_create and codex has 0 in `story`.
    if len(steps or ()) >= 2:
        late = 0
        for st in list(steps)[-2:]:
            span = st.get("screens") or [0, 0]
            late += sum(1 for sc in screens[span[0]:span[1]]
                        for r in str(sc).splitlines()
                        if r.strip() and chain.classify_row(r) == chain.TOOL)
        if not late:
            tail = ", ".join(str(st.get("key")) for st in list(steps)[-2:])
            return (f"tool rows stop before the end of the journey — none inside the final steps "
                    f"({tail}), so the CLI stalled after an earlier step while the loop kept "
                    f"sending")
    return ""


def _not_ready_reason(screen: str) -> str:
    """Why this pane is not ready to be driven, or "" if nothing says it is not.

    A NEGATIVE test on purpose. "Is it at a prompt?" has a different answer per CLI and would
    become a second protocol to maintain; "is it sitting on something that is definitely not the
    journey" is checkable across all eight and each marker is one an actual capture produced.
    It cannot be complete — a CLI can be stuck on something nobody has seen — so the gate is a
    floor under the failure mode, not a proof of readiness, and it says so where it fires.
    """
    low = (screen or "").lower()
    for needle, meaning in _NOT_READY:
        if needle in low:
            return f"{meaning} (screen contains {needle!r})"
    return ""


def collect(cli: str, corpus: Path, args) -> int:
    runtime, boot_s = PROFILES[cli]
    scratch = Path(tempfile.mkdtemp(prefix=f"rig-{cli}-"))
    workdir = Path(tempfile.mkdtemp(prefix=f"rig-ws-{cli}-"))
    m = _mods(scratch)
    if not m.ptyd.health().get("ok"):
        _log("FATAL: ptyd unreachable")
        return 2
    # THE COLLECTOR RUNS DIRECT TOO — operator correction 2026-08-11: V2 hosted crews run like
    # V1, direct PTY terminal processes in the assigned worktree with normal HOME and
    # credentials. The confined-workspace spawn this replaced is discarded; the corpus is
    # MORE production-faithful for it, because the pane now sees exactly what an operator's
    # pane sees.
    #
    # Same shape as `scripts/live_matrix.py`: spawn through ptyd with the argv the ALLOWLIST
    # declares (`config.crew_runtime_argv`), in the per-collection workdir, with the generous
    # env — leaving it out is not a smaller change than it looks. `spawn_crew_agent` passes
    # `actions._agent_env()` — 107 keys on this host — and ptyd falls back to its own
    # `_base_env()` (6: HOME, LANG, LC_ALL, PATH, SHELL, USER) when a caller sends none.
    # `spawn_agent_pane`'s docstring calls the generous env "PROVEN required — codex exits
    # under a minimal env", and this module's own allowlist argument cites that same evidence.
    argv = m.config.crew_runtime_argv(runtime)
    spawn = m.ptyd.spawn(argv=argv, cwd=str(workdir),
                         env=m.actions._agent_env(),
                         cols=args.cols, rows=args.rows, label=runtime)
    if not (spawn.get("id") or spawn.get("pane_id")):
        shutil.rmtree(workdir, ignore_errors=True)
        _log(f"FATAL: spawn failed: {spawn!r}")
        return 2
    pane_id = spawn.get("id") or spawn.get("pane_id")
    _log(f"{cli}: pane {pane_id} direct in {workdir} (like V1: normal HOME, normal credentials)")

    out = corpus / cli
    if out.exists():
        shutil.rmtree(out)
    (out / "screens").mkdir(parents=True)
    (out / "ring").mkdir(parents=True)
    shots: List[str] = []
    manifest = {"cli": cli, "pane_id": pane_id, "workdir": str(workdir),
                "spawn": {"path": "direct ptyd /sessions (like V1, operator correction "
                                  "2026-08-11)", "argv": argv, "home": "inherited"},
                "steps": [],
                "geometry": "", "collected_at": datetime.now().isoformat(timespec="seconds")}

    def snap() -> None:
        """Keep the rendered screen — skipping only a byte-identical repeat of the last one, so
        the corpus stays the pane's real sequence of DISTINCT frames."""
        try:
            cap = m.holo.capture(pane_id) or ""
        except Exception:
            return
        if cap.strip() and (not shots or cap != shots[-1]):
            shots.append(cap)

    def poll(seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            snap()
            time.sleep(2.0)

    try:
        time.sleep(boot_s)
        for attempt in range(1, 5):
            m.ptyd.resize(pane_id, args.cols, args.rows)
            time.sleep(2.0 if attempt == 1 else 1.5)
            rows_seen = len((m.holo.capture(pane_id) or "").splitlines())
            if rows_seen >= args.rows - 8:
                break
        sess = m.ptyd.get_session(pane_id) or {}
        manifest["geometry"] = f"{sess.get('cols')}x{sess.get('rows')}"
        _log(f"{cli}: geometry {manifest['geometry']}")
        try:
            from conveyor_engine import panes
            _log(f"{cli}: trust confirm {panes._confirm_trust(pane_id)}")
        except Exception as exc:                                        # noqa: BLE001
            _log(f"{cli}: trust confirm raised ({exc!r})")
        time.sleep(1.0)
        # THE READINESS GATE. Refuse to drive a pane that is on a login, a migration prompt or its
        # own error — and refuse LOUDLY, with the CLI's own message, so the artifact is
        # "blocked, and here is why" rather than a corpus collected from a dialog.
        _boot = m.holo.capture(pane_id) or ""
        _blocked = _not_ready_reason(_boot)
        if _blocked:
            _log(f"{cli}: BLOCKED — {_blocked}")
            manifest.update(status="BLOCKED", blocked_reason=_blocked,
                            blocked_screen_tail=_boot.strip()[-600:])
            (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
            return 3
        ident = m.chat.resolve_pane(pane_id)            # frozen while the pane is ALIVE
        manifest["identity"] = {k: ident.get(k) for k in
                                ("pane_id", "addr", "pid", "process_start_time", "runtime",
                                 "command", "cwd")}

        for step in PROTOCOL:
            first = len(shots)
            if step.door == "sendbox":
                import asyncio
                from api.pane_actions import api_pane_send
                resp = asyncio.run(api_pane_send(pane_id, {"pane_id": pane_id, "text": step.text,
                                                           "enter": True}))
                status = resp.status_code
            else:
                # DECLARE the human source. Without it ptyd files these bytes as machine input
                # (correctly — this endpoint also carries crew briefings and /model), so every
                # corpus collected before 2026-08-04 has NO ledger for its terminal door at all
                # and `replay` has to mint the events from the manifest instead.
                m.ptyd.input(pane_id, step.text.encode("utf-8"), source="direct_terminal")
                time.sleep(0.6)
                m.ptyd.input(pane_id, b"\r", source="direct_terminal")
                status = None
            _log(f"{cli}: [{step.key}] via {step.door}"
                 + (f" -> HTTP {status}" if status else ""))
            poll(step.settle_s)
            # One RING strip per step. The visible screen is what the sweep is fed, but some CLIs
            # never paint the submitted prompt there at all (codex 0.14x is one), and the only way
            # to say whether that turn is RECOVERABLE — rather than merely unrecorded — is to look
            # at what the PTY actually carried. This is diagnostic evidence for the feed question,
            # never an input to the replay.
            ring_shape = None
            try:
                ring = m.holo.capture(pane_id,
                                      scrollback=m.config.LIVE_PANE_SCROLLBACK) or ""
                (out / "ring" / f"{step.key}.txt").write_text(ring, encoding="utf-8")
                seen_in_ring = step.text[:28] in ring
                # MEASURE THE ARTIFACT, not just its size. 342 KB is a healthy-looking file and
                # opencode's was one line of it. Recorded per step so the verdict below is read
                # off the run rather than asserted about it.
                ring_shape = _ring_shape(ring, _cols_of(manifest))
            except Exception:                                           # noqa: BLE001
                seen_in_ring = None
            manifest["steps"].append({"key": step.key, "door": step.door, "text": step.text,
                                      "screens": [first, len(shots)],
                                      "http": status, "text_in_ring": seen_in_ring,
                                      "ring": ring_shape})
        # THE POSITIVE FLOOR, after the run. The boot gate cannot see a cause it has not met;
        # these ask what the run PRODUCED: every step's text reaching the pane, at least one tool
        # row, and tool activity inside the final steps. Together they catch "never received it",
        # "received it and produced nothing", and "produced some of it and stopped" — the third
        # added after an audit measured that the first two pass a capture truncated one screen
        # past its first tool row. A collection that fails is BLOCKED with its evidence.
        _no_journey = _no_journey_reason(shots, manifest["steps"])
        if _no_journey:
            _log(f"{cli}: BLOCKED after the run — {_no_journey}")
            manifest.update(status="BLOCKED", blocked_reason=_no_journey, screens=len(shots),
                            blocked_screen_tail=(shots[-1] if shots else "").strip()[-600:])
            (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
            return 3
        _log(f"{cli}: {len(shots)} distinct screens")
        # NOT a blocker: the screens are the corpus and they are fine. This says the RING is not
        # usable as lines, in the manifest, so the two open items that want to read it find the
        # answer before they build on it rather than after.
        _ring_note = _unstructured_ring_reason(
            _merged_ring_shape(manifest["steps"]), _cols_of(manifest))
        manifest["ring_structured"] = not _ring_note
        manifest["ring_note"] = _ring_note
        if _ring_note:
            _log(f"{cli}: RING NOT LINE-STRUCTURED — {_ring_note}")
    finally:
        try:
            m.ptyd.kill(pane_id, force=True)
        except Exception:                                               # noqa: BLE001
            pass
        shutil.rmtree(workdir, ignore_errors=True)
        shutil.rmtree(scratch, ignore_errors=True)

    for i, shot in enumerate(shots):
        (out / "screens" / f"{i:04d}.txt").write_text(shot, encoding="utf-8")
    manifest["screens"] = len(shots)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _log(f"{cli}: corpus written to {out}")
    return 0


# ─────────────────────────────────────────────────────────────────────────────
# ANALYSE — what does this CLI's own parser make of its own screens?
# ─────────────────────────────────────────────────────────────────────────────

def _load(corpus: Path, cli: str):
    """(manifest, screens) for one CLI — from the loose collect output, or from the PACKED
    ``<cli>.corpus.json.gz`` that ships as a test fixture (see ``pack``)."""
    packed = corpus / f"{cli}.corpus.json.gz"
    if packed.exists():
        import gzip
        blob = json.loads(gzip.decompress(packed.read_bytes()).decode("utf-8"))
        return blob["manifest"], blob["screens"]
    d = corpus / cli
    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    screens = [p.read_text(encoding="utf-8")
               for p in sorted((d / "screens").glob("*.txt"))]
    return manifest, screens


def pack(cli: str, corpus: Path, args) -> int:
    """Freeze a collected corpus into ONE gzipped file, so the evidence a guard was calibrated
    against can ship beside the guard instead of living only in a run directory. Loose screens
    are ~280 KB per CLI; packed they are a few tens of KB, which is what makes committing the
    real thing practical — and a guard calibrated against a corpus nobody can re-run is a guard
    nobody can check."""
    import gzip
    manifest, screens = _load(corpus, cli)
    dst = Path(args.pack_to or corpus) / f"{cli}.corpus.json.gz"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(gzip.compress(
        json.dumps({"manifest": manifest, "screens": screens}).encode("utf-8"), 9))
    print(f"{cli}: {len(screens)} screens -> {dst} ({dst.stat().st_size // 1024} KB)")
    return 0


def _sent_texts(manifest) -> List[str]:
    return [s["text"] for s in manifest["steps"]]


def classify(block: str, sent: List[str]) -> str:
    """``"genuine"`` / ``"polluted"`` / ``"tear"`` for one parsed user block.

    The three-way split is the point. A block that IS a sent text (or a half-rendered prefix of
    one) is genuine. A block that STARTS as a sent text and then carries foreign material —
    ``hi 5 6``, ``hi … +49 lines``, ``hi │ ▘▘ ▝▝ │ Added Claude Opus 5…`` — is POLLUTED: the turn
    is real but a repaint spliced a code gutter or a banner into it, so the archive would store
    words the operator did not type inside a turn they did. Counting those as genuine (a plain
    prefix test does) hides the defect completely. Everything else is a tear."""
    b = " ".join(block.split())
    for t in sent:
        t = " ".join(t.split())
        if b == t or t.startswith(b):
            return "genuine"
        if b.startswith(t):
            return "polluted"
    return "tear"


def _is_genuine(block: str, sent: List[str]) -> bool:
    """True when the block is a clean rendering of something this run sent."""
    return classify(block, sent) == "genuine"


def analyse(cli: str, corpus: Path, args) -> int:
    scratch = Path(tempfile.mkdtemp(prefix=f"rig-an-{cli}-"))
    m = _mods(scratch)
    manifest, screens = _load(corpus, cli)
    sent = _sent_texts(manifest)
    parser = getattr(m.loops, PARSER_ATTR[cli])
    pair = m.extractors.extractors_for(cli)

    genuine, polluted, tears, suppressed, tools, codes = [], [], [], [], set(), set()
    for shot in screens:
        rows = shot.splitlines()
        try:
            out = parser.parse(rows, include_tools=False)
        except TypeError:
            out = parser.parse(rows)
        for i, ln in enumerate(out):
            if ln != "❯ user":
                continue
            body: List[str] = []
            for nxt in out[i + 1:]:
                if nxt in ("❯ user", "● assistant"):
                    break
                body.append(nxt)
            block = "\n".join(body).strip()
            if not block:
                continue
            {"genuine": genuine, "polluted": polluted,
             "tear": tears}[classify(block, sent)].append(block)
        # THE BLIND SPOT: a row the parser SUPPRESSES emits no block, so counting emitted blocks
        # says every genuine turn survived even when a guard is eating them. Measure the other
        # direction too — a sent text visible on THIS screen that produced no user block.
        flat = " ".join("\n".join(out).split())
        rows_ws = [" ".join(r.split()) for r in shot.splitlines()]
        for t in sent:
            tw = " ".join(t.split())
            # The sent text must be a ROW of its own (bar a leading prompt glyph), not merely a
            # substring: "hi" occurs inside half the words on a screen, and counting those makes
            # every short prompt look suppressed.
            on_screen = any(r == tw or r.endswith(" " + tw) or r[2:] == tw for r in rows_ws)
            if on_screen and tw not in flat:
                suppressed.append(t)
        if pair:
            for c in pair[0](rows):
                tools.add((c.get("tool"), c.get("target")))
            code_fn = pair[1]
            mod = sys.modules.get(getattr(code_fn, "__module__", "") or "")
            changes = (code_fn(rows, pane_key=cli) if getattr(mod, "WANTS_PANE_KEY", False)
                       else code_fn(rows))
            for ch in changes:
                codes.add((ch.get("tool"), ch.get("file_path")))

    uniq_tears = sorted({" ".join(t.split())[:110] for t in tears})
    report = {
        "cli": cli,
        "screens": len(screens),
        "geometry": manifest.get("geometry"),
        "sent": sent,
        "genuine_user_blocks": len(genuine),
        "distinct_genuine": sorted({" ".join(g.split())[:60] for g in genuine}),
        "polluted_blocks": len(polluted),
        "distinct_polluted": sorted({" ".join(g.split())[:110] for g in polluted}),
        "suppressed_genuine": len(suppressed),
        "distinct_suppressed": sorted(set(suppressed)),
        "tear_blocks": len(tears),
        "distinct_tears": uniq_tears,
        "tool_calls": sorted(f"{t}({g})" for t, g in tools if t),
        "code_changes": sorted(f"{t}:{f}" for t, f in codes if f),
        "prompt_in_ring": {s["key"]: s.get("text_in_ring") for s in manifest["steps"]},
        "ring_structured": manifest.get("ring_structured"),
        "ring_note": manifest.get("ring_note", ""),
    }
    (corpus / cli / "shape.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    shutil.rmtree(scratch, ignore_errors=True)

    print(f"\n=== {cli}  ({len(screens)} screens @ {report['geometry']}) ===")
    print(f"  genuine user blocks : {len(genuine)}  {report['distinct_genuine']}")
    print(f"  POLLUTED blocks     : {len(polluted)}  ({len(report['distinct_polluted'])} distinct)")
    for t in report["distinct_polluted"][:4]:
        print(f"      {t!r}")
    print(f"  SUPPRESSED genuine  : {len(suppressed)}  {sorted(set(suppressed))[:3]}")
    print(f"  TEAR blocks         : {len(tears)}  ({len(uniq_tears)} distinct)")
    for t in uniq_tears[:6]:
        print(f"      {t!r}")
    print(f"  tool calls seen     : {report['tool_calls'][:8]}")
    print(f"  code changes seen   : {report['code_changes'][:8]}")
    ring = {s["key"]: s.get("text_in_ring") for s in manifest["steps"]}
    if any(v is not None for v in ring.values()):
        print(f"  prompt in PTY ring  : {ring}")
    return 0 if not (tears or polluted or suppressed) else 1


# ─────────────────────────────────────────────────────────────────────────────
# REPLAY — the corpus through the real sweep into the real three stores
# ─────────────────────────────────────────────────────────────────────────────

# ─────────────────────────────────────────────────────────────────────────────
# THE LEDGER — ptyd's real InputLedger, fed from the corpus MANIFEST STEPS
# ─────────────────────────────────────────────────────────────────────────────

class CorpusLedger:
    """ptyd's REAL :class:`InputLedger`, plus the two routes the chain reads it through.

    Until this existed the corpus rig — 8 CLIs x 490 real screens, the most realistic input
    this project owns — replayed with the ledger consumer **dead**. Every user turn came
    from the rendered screen, which is the thing under test, so the harness could only ever
    confirm that it agreed with itself.

    **Events derive from the MANIFEST STEPS** — what ``collect`` actually submitted, through
    which door, before which screen index (``step["screens"][0]``) — and are **never**
    re-derived from the screens. That ordering is the entire point. A screen-derived ledger
    would agree with the screen parser by construction, and the two checks this unlocks are
    exactly the ones a screen cannot answer: codex never paints the submitted prompt at all,
    and grok's one-turn-wide window cannot express the same message twice.

    The terminal door is replayed with ``source="direct_terminal"`` because the protocol step
    says a human submitted that text at the terminal. Note that ``collect`` itself drove that
    door through ``ptyd_client.input`` with **no declared source** for corpora collected
    before 2026-08-04, which ptyd correctly records as machine input — so those captures
    carry no ledger of their own and this replay is the only place the terminal door has one.
    ``collect`` now declares the source, so the next collection carries it live.
    """

    def __init__(self, ledger_cls, is_human, session_started_at):
        self._led = ledger_cls()
        self._is_human = is_human
        # THE session instance, taken from the corpus's own captured identity. It is not a
        # cosmetic stamp: `(sid, session_started_at)` is indivisible to the consumer, which
        # re-validates it at every step that could have raced a pane recycle and aborts the
        # tick with zero writes when it disagrees. A frozen placeholder here made every tick
        # abort with "stale pane row … names a different session instance than the ledger" —
        # the real guard, correctly refusing to write one session's turns into another's chat.
        self.SESSION_STARTED_AT = session_started_at
        self.submitted: list = []          # (source, text) in commit order — for assertions

    # -- the WRITE route (ptyd_client.input) ---------------------------------
    def input(self, sid, data, source=None, atomic=False):
        src = source if self._is_human(source) else None
        msgs, *_state = self._led.assemble(data, src, atomic=atomic)
        events = self._led.commit(msgs, src)
        for event in events:
            self.submitted.append((src or "", event.get("text", "")))
        return {"ok": True, "written": len(data), "dropped": 0, "input_seq": self._led.seq,
                "input_events": events, "session_started_at": self.SESSION_STARTED_AT}

    # -- the READ route (ptyd_client.input_log) ------------------------------
    def input_log(self, sid, after: int = 0):
        """The daemon's own response shape, field for field.

        Built from the same four ``InputLedger`` accessors ``PtySession`` delegates to
        (``session.py:382-396``). That is an argument, not a proof, and it was cited here as one
        for a while: this docstring named a test file that did not exist. It exists now —
        ``tests/test_rig_ledger_seam_parity.py`` drives the SAME traffic through ptyd's real
        FastAPI app over a real pty child and through this class, and compares both envelopes,
        the event record shape, and every non-clock field. Four runtime sabotages of these two
        methods each fail it.
        """
        pending = self._led.pending()
        # every submitted line numbered, machine-only ones as a fingerprint — the daemon's own
        # `after` -> line rule (daemon.input_log)
        after_line = 0
        if after:
            held = self._led.since(0)
            after_line = next((e["line"] for e in reversed(held) if e["seq"] <= after), 0)
        return {"ok": True,
                "seq": self._led.seq,
                "first_seq": self._led.first_seq,
                "gap": self._led.gap_after(after),
                "session_started_at": self.SESSION_STARTED_AT,
                "line": self._led.line,
                "machine": self._led.machine_since(after_line),
                # the unsent line (PtySession.input_pending), as the daemon now answers
                "pending_chars": len(pending.strip(" \t\r\n")),
                "pending_sources": list(self._led.pending_sources()),
                # the exact line as a digest and the guards applied (card
                # send-gate-finish-the-train-s-own-send) — the daemon's envelope, field for field
                "pending_digest": __import__("hashlib").sha256(
                    pending.encode("utf-8", "surrogatepass")).hexdigest(),
                "line_guards": ["empty", "own", "exact"],
                "events": self._led.since(after)}

    # -- feeding it from the manifest ----------------------------------------
    def submit_terminal(self, text: str) -> None:
        """One human submission at the direct-terminal door: the text, then the Enter.

        Two writes, exactly as ``collect`` drives the door — the ledger assembles across
        write boundaries, and doing it in one write would skip that assembly entirely.
        """
        self.input(None, text.encode("utf-8"), source="direct_terminal")
        self.input(None, b"\r", source="direct_terminal")


def _steps_by_first_screen(manifest) -> dict:
    """``screen index -> [step]`` — when each submission happened, from the MANIFEST.

    ``collect`` records ``screens: [first, last)`` per step, so the submission that produced
    a frame is known without reading the frame. Sampling (``--every``/``--phase``) changes
    which frames the SWEEP sees; it must never change when a human pressed Enter.
    """
    due: dict = {}
    for step in manifest.get("steps") or []:
        span = step.get("screens") or [0, 0]
        due.setdefault(int(span[0]), []).append(step)
    return due


@dataclass
class Findings:
    cli: str
    checks: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(c[1] for c in self.checks)

    def add(self, name, ok, detail=""):
        self.checks.append((name, bool(ok), str(detail)))


def replay(cli: str, corpus: Path, args) -> int:
    scratch = Path(tempfile.mkdtemp(prefix=f"rig-rp-{cli}-"))
    m = _mods(scratch)
    manifest, screens = _load(corpus, cli)
    ident = manifest["identity"]
    pane_id = ident["pane_id"]
    f = Findings(cli=cli)

    real = (m.holo.list_panes_rich, m.holo.capture, m.chat.resolve_pane)
    cur = {"screen": "", "history": []}
    guard = _config_restored(m.config).__enter__()
    # Point the stores at THIS run's scratch explicitly. _mods() sets the OBSERVATORY_*_DIR env
    # vars, but observatory.config reads those at IMPORT — inside a test process it was imported
    # long ago, so the env has no effect and every replay would write into one shared store. Four
    # sampling phases in one process then accumulate into the same chat and read as duplicated
    # turns (kimi showed 10/14/19 turns for six sends; standalone it is six). A harness that
    # cannot isolate its own runs invents the defect it is looking for.
    m.config.CHAT_HISTORY_DIR = scratch / "chat_history"
    m.config.CODE_HISTORY_DIR = scratch / "code_history"
    m.config.TOOL_CALLS_DIR = scratch / "tool_calls"
    m.config.CHAT_HISTORY_ARCHIVE_KINDS = (cli,)
    m.config.CHAT_HISTORY_ASSISTANT_SOURCES = (cli,)
    if getattr(args, "force_arm", False):
        # INVESTIGATION ONLY: arm a kind the product ships DISARMED, to see what its screens
        # would do to the store. That is how a kind earns its place on the shipped list — and
        # why the gate must NOT do it: a gate that tests a configuration nobody runs proves
        # nothing about the product, and would let a disarmed CLI's fabrication read as a
        # "known limit" of the shipped system.
        m.config.CHAT_HISTORY_DIRECT_TERMINAL_KINDS = ("*",)
    if getattr(args, "consumer_only", False):
        # THE PHASE 6 CONFIGURATION, and the exact inverse of --force-arm above. Six of the eight
        # profiles ship ARMED (config.DEFAULT_DIRECT_TERMINAL_KINDS), so for those the shipped
        # replay reads two lanes at once and cannot answer the card's question: with the ledger
        # consumer as the SOLE identity source for terminal turns, does this CLI replay clean?
        # Emptying the tuple disarms every kind (ingress.direct_armed returns False for any
        # runtime once "*" is absent and the list is empty), leaving the consumer and the
        # send-box composer — the two doors that carry their own identity — as the only sources.
        #
        # This is EVIDENCE, not a gate: retirement of the screen lane is a separate, human-approved
        # step, and a clean row here is an argument for that decision, never the decision itself.
        m.config.CHAT_HISTORY_DIRECT_TERMINAL_KINDS = ()
    # THE DOOR STATE THIS REPLAY ACTUALLY RAN UNDER, read from production's own predicate rather
    # than from the flag that asked for it. A note rendered from `args.consumer_only` would print
    # "DISARMED" just as happily with the assignment above deleted: it would report the intent and
    # not the configuration. That is the shape that has now caught nine name-bound checks on this
    # card, and an evidence table is exactly where it would do the most damage.
    door_armed = m.ingress.direct_armed(cli)
    # The pane ROW the sweep and the consumer both read. It must carry pid + start, because
    # the consumer builds its own identity from this row (ledger_consumer._pane_from_row)
    # while the send route uses resolve_pane's — and store._identity_key hashes
    # ``pane_id|pid|start``. A row without them lands the consumer's turns in a DIFFERENT
    # chat file from the sweep's, which reads as "the consumer recorded nothing".
    pane_row = {"pane_id": pane_id, "addr": pane_id, "agent_kind": cli, "command": cli,
                "pid": ident.get("pid"), "created_at": ident.get("process_start_time"),
                "cwd": ident.get("cwd")}
    m.holo.list_panes_rich = lambda: [dict(pane_row)]

    # THE CAPTURE SEAM IS SCROLLBACK-BLIND, deliberately and temporarily. Production calls
    # `capture(addr, scrollback=config.LIVE_PANE_SCROLLBACK)` — the STRIP render of the whole ring
    # (the value is inert: capture reads only whether `scrollback` is None) — while this stub
    # swallows the kwarg and answers with the 43-row visible screen.
    #
    # THE AFFECTED SET IS hermes, kimi AND qwen, AND IT IS NOT READ OFF THAT CALL. `loops.py:307`
    # passes `scrollback=` for FOUR kinds — antigravity too — and `:310` gives antigravity a second
    # capture whose production value differs. The three come from the MEASURED
    # `SCROLLBACK_WIRING_COST` delta in tests/test_cli_corpus_replay.py (each corpus replayed
    # blind, then wired, and differenced), where antigravity is listed `unchanged` on
    # purpose: under the retired 1-vs-400 reading it was the worst-affected CLI in the record and
    # is in fact not affected at all. loops.py:300-306 exists because a reader modelled this seam
    # from prose and invented a whole CLI's row in a real measurement; deriving the set from the
    # call site is that same move, and this comment used to make it.
    #
    # For those three of the eight CLIs the corpus therefore replays a code path
    # production does not use, and that is not a small gap: the scrollback window is the
    # AMPLIFIER that turned a live qwen leak into 534 turns for 5 sends, because more repaints of
    # the same conversation visible at once means more candidates per sweep.
    #
    # WHAT TURNING IT ON COSTS is measured, dated and structured in
    # `tests/test_cli_corpus_replay.py::SCROLLBACK_WIRING_COST` rather than described here. The
    # numbers that used to sit in this comment were taken on 2026-08-04 and three of their five
    # rows were wrong by 2026-08-06 — a cost estimate in prose is a cost estimate nothing
    # re-derives. It is the delta against this blind stub, so a standing waiver is not counted as
    # something the wiring caused.
    #
    # Left blind rather than shipped red: every check it newly fails is in the NON-WAIVABLE five,
    # so each needs its own diagnosis before it can be recorded, and a gate that is red on arrival
    # teaches nobody anything. Wire `_capture` to honour `scrollback` and re-measure.
    m.holo.capture = lambda addr, **kw: _capture_model(cur, **kw)
    m.chat.resolve_pane = lambda pid: dict(ident)
    try:
        # The SEND-BOX step is replayed through the real route so its turn enters at its own
        # door, exactly as it did live; the sweep then sees its echo among the screens.
        import asyncio
        from api.pane_actions import api_pane_send
        sent_ok = {"v": True}
        # The seam is ptyd itself, and the assembly is ptyd's OWN ledger. Stubbing
        # `send_to_pane_by_id` and INVENTING the committed event skipped `actions`,
        # `ptyd_client` and the ledger, so the rig could only ever confirm that it agreed with
        # its own idea of ptyd — which is how a composer path that recorded nothing passed here.
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
        from ptyd.input_ledger import InputLedger, is_human
        ledger = CorpusLedger(InputLedger, is_human,
                              ident.get('process_start_time') or ident.get('created_at'))

        # BOTH ptyd routes now come off the same real ledger. Wiring only the write half is
        # what left the consumer dead here: it reads through input_log, and with that route
        # absent every tick returned "input_log unreadable" and moved no cursor.
        m.ptyd.input = ledger.input
        m.ptyd.input_log = ledger.input_log
        m.holo.list_panes = lambda: [{"pane_id": pane_id, "addr": pane_id}]

        # The sweep RUNS THE CONSUMER ITSELF (runtime/loops.py:239), gated on
        # CHAT_HISTORY_LEDGER_CONSUMER_ENABLED. Until this rig stubbed the READ route the
        # consumer inside that call always got None from a dead ptyd and did nothing, which is
        # why the corpus never exercised it. So the rig must NOT call consume_panes a second
        # time — that would double every tick — and `--no-consumer` must flip the real switch
        # rather than skip a call the sweep makes anyway.
        consumer_on = not getattr(args, "no_consumer", False)
        m.config.CHAT_HISTORY_LEDGER_CONSUMER_ENABLED = consumer_on
        consumed_total = {"appended": 0, "replayed": 0, "quarantined": 0, "dropped": 0,
                          "overflowed": 0, "gaps": 0, "errors": 0}
        _real_consume = m.consumer.consume_panes

        def _counting_consume(panes, **kw):
            rep = _real_consume(panes, **kw)
            for key in consumed_total:
                consumed_total[key] += int(rep.get(key) or 0)
            return rep

        m.consumer.consume_panes = _counting_consume
        # The consumer keeps PROCESS-local state (the instance memo, error streaks). Two
        # replays in one pytest process would otherwise carry the first run's memo into the
        # second and read its own scratch cursor from a deleted directory.
        m.consumer._instance_memo.clear()
        m.consumer._error_streaks.clear()
        m.consumer._error_last.clear()
        m.consumer._overflow_warned.clear()

        def _sendbox(text: str) -> None:
            # Two calls, exactly as both composers do it (static/app.js:1322 and :5635).
            asyncio.run(api_pane_send(pane_id, {"pane_id": pane_id, "text": text}))
            asyncio.run(api_pane_send(pane_id, {"pane_id": pane_id, "key": "enter"}))

        due = _steps_by_first_screen(manifest)
        skip_sendbox = getattr(args, "no_sendbox", False)
        # ``--every N`` models the SAMPLING CADENCE. The corpus is every distinct frame at ~2 s;
        # the live sweep fires every ~8 s, so it sees roughly every 4th of them. Replaying all of
        # them is a deliberate stress test — a guard that only holds at a low sampling rate is a
        # guard that fails the first time a pane is busy — but the production rate is the number
        # that describes today's behaviour, and the rig reports whichever is asked for.
        #
        # SUBMISSION is not sampled. A step is submitted at its own screen index whatever
        # --every/--phase are, because sampling changes what the SWEEP sees, never when the
        # operator pressed Enter. Skipping a submission with its frame would have made the
        # ledger a function of the sampling offset — the harness inventing its own input.
        for i, shot in enumerate(screens):
            for step in due.get(i, ()):
                if step["door"] == "sendbox":
                    if not skip_sendbox:
                        _sendbox(step["text"])
                else:
                    ledger.submit_terminal(step["text"])
            if (i - getattr(args, "phase", 0)) % max(1, args.every):
                continue
            cur["screen"] = shot
            cur["history"].append(shot)   # only the scrollback model reads this
            # ONE call, the production one. `_archive_chat_history_once` runs the consumer
            # first and the screen sweep second — that order is load-bearing, and reproducing
            # it here instead would be the rig agreeing with its own idea of production.
            m.loops._archive_watch.clear()
            m.loops._archive_chat_history_once()
        # One last sweep: the final submission's ledger event can arrive after the last frame
        # the sampler kept, and a turn the operator really sent must not depend on that.
        m.loops._archive_watch.clear()
        m.loops._archive_chat_history_once()
    finally:
        m.holo.list_panes_rich, m.holo.capture, m.chat.resolve_pane = real
        try:
            m.consumer.consume_panes = _real_consume
        except NameError:                                               # pragma: no cover
            pass

    cid = m.chat.lookup_chat_id(ident)
    rec = m.chat.read_chat(cid) if cid else None
    turns = (rec or {}).get("turns_detail") or []
    users = [t for t in turns if t["role"] == "user"]
    asst = [t for t in turns if t["role"] == "assistant"]
    md = (rec or {}).get("markdown", "")
    sent = _sent_texts(manifest)

    from tool_calls import store as tstore
    from code_history import store as cstore
    tpath, cpath = tstore._path(cid), cstore._path(cid)
    tool_rows = ([ln for ln in tpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
                 if tpath.exists() else [])
    code_text = cpath.read_text(encoding="utf-8") if cpath.exists() else ""

    f.add("a chat file exists", bool(rec), cid or "none")
    f.add("every step is a user turn, in order",
          [" ".join(t["text"].split())[:len(" ".join(s.split()))] for t, s in zip(users, sent)]
          == [" ".join(s.split()) for s in sent[:len(users)]] and len(users) == len(sent),
          f"{len(users)} user turns for {len(sent)} sends")
    # PROVENANCE, checked at EVERY door and not just the first. The previous version asserted
    # `users[0]["source"] == SENDBOX` — one turn of six. An auditor relabelled every
    # direct-terminal turn as observatory_sendbox at the seam the sweep writes through and the
    # gate stayed green: five doors unchecked, and a turn attributed to the wrong door is a turn
    # attributed to the wrong person. The manifest records the door each step was actually sent
    # through, so the expectation is derived from the run rather than hardcoded.
    doors = [s.get("door") for s in (manifest.get("steps") or [])]
    want_src = [m.ingress.SENDBOX if d == "sendbox" else m.ingress.DIRECT for d in doors]
    got_src = [t["source"] for t in users]
    f.add("every step carries the provenance of the door it came through",
          got_src == want_src,
          f"got {got_src} want {want_src}" if got_src != want_src else f"{len(got_src)} doors")
    f.add("the repeated 'hi' is TWO turns, one per door",
          sum(1 for t in users if t["text"].strip() == "hi") == 2,
          f"{sum(1 for t in users if t['text'].strip() == 'hi')}")
    f.add("no user turn this run did not send",
          all(_is_genuine(t["text"], sent) for t in users),
          [t["text"][:40] for t in users if not _is_genuine(t["text"], sent)])
    a_texts = [t["text"] for t in asst]
    pairs = _growing_prefix_pairs(a_texts)
    near = sum(1 for i, j in pairs if j == i + 1)
    # NAME THE SECTIONS, not just the count. The record this feeds already had to describe kimi's
    # pairs as "assistant[2]/[3] (150 -> 429 chars)" in prose, hand-derived after the fact; a
    # count alone cannot be checked by the next person, and a defect that moves from adjacent to
    # non-adjacent looks identical in a bare number.
    f.add("no growing-prefix assistant duplicates", not pairs,
          "{} ({} adjacent, {} non-adjacent): {}".format(
              len(pairs), near, len(pairs) - near,
              ", ".join(f"asst[{i}]/[{j}] {len(a_texts[i])}->{len(a_texts[j])}"
                        for i, j in pairs[:4])) if pairs else 0)
    f.add("no assistant section repeats another verbatim",
          len({t["text"] for t in asst}) == len(asst),
          f"{len(asst)} sections / {len({t['text'] for t in asst})} distinct")
    f.add("tool calls reached the tool_calls store", bool(tool_rows), f"{len(tool_rows)} rows")
    f.add("the snake file reached the code_history store", SNAKE in code_text)
    leak_rows = [ln for ln in md.splitlines() if is_tool_or_code_row(ln)]
    f.add("the conversation carries no tool/code ROWS", not leak_rows,
          f"{len(leak_rows)} row(s): " + " | ".join(r.strip()[:70] for r in leak_rows[:3])
          if leak_rows else "")
    f.notes.append(f"replayed every {args.every} screen(s) of {len(screens)} "
                   f"at phase {getattr(args, 'phase', 0)}")
    if consumer_on:
        f.add("the ledger consumer ran and recorded turns",
              consumed_total["appended"] > 0 and consumed_total["errors"] == 0,
              ", ".join(f"{k}={v}" for k, v in consumed_total.items()))
        f.notes.append(f"ledger: {len(ledger.submitted)} committed event(s) from "
                       f"{len(manifest.get('steps') or [])} manifest steps")
    else:
        f.notes.append("LEDGER CONSUMER DISABLED (--no-consumer): user turns from the screen "
                       "alone — this is the sabotage configuration, not a result")
    f.notes.append(f"screen-derived direct-terminal door: {'ARMED' if door_armed else 'DISARMED'} "
                   f"(ingress.direct_armed({cli!r}) at replay time)"
                   + ("  <- --consumer-only: the ledger consumer is the sole identity source for "
                      "terminal turns" if getattr(args, "consumer_only", False) else ""))
    f.notes.append(f"user turns: {[(t['text'][:34], t['source']) for t in users]}")
    f.notes.append(f"assistant lens: {[len(t['text']) for t in asst]}")
    f.notes.append(f"tools: {len(tool_rows)} rows; code entries mentioning {SNAKE}: "
                   f"{code_text.count(SNAKE)}")
    guard.__exit__()
    shutil.rmtree(scratch, ignore_errors=True)

    print(f"\n=== {cli} replay: {'PASS' if f.ok else 'FAIL'} ===")
    for name, ok, detail in f.checks:
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    for n in f.notes:
        print(f"  · {n}")
    if (corpus / cli).is_dir():        # a loose collect output; a packed corpus has no dir
        (corpus / cli / "replay.json").write_text(
            json.dumps({"cli": cli, "ok": f.ok, "checks": f.checks, "notes": f.notes}, indent=2),
            encoding="utf-8")
    return 0 if f.ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("mode", choices=("collect", "analyse", "replay", "pack"))
    ap.add_argument("--cli", action="append", choices=sorted(PROFILES))
    ap.add_argument("--corpus", default=str(DEFAULT_CORPUS))
    ap.add_argument("--cols", type=int, default=122)
    ap.add_argument("--rows", type=int, default=43)
    ap.add_argument("--pack-to", help="directory to write packed corpora into (pack mode)")
    ap.add_argument("--every", type=int, default=1,
                    help="replay every Nth captured screen (4 ~ the live 8s sweep cadence)")
    ap.add_argument("--no-sendbox", action="store_true",
                    help="TERMINAL-ONLY design probe: make the composer a pure pipe that records "
                         "nothing, so the CLI's own screen is the single source of truth")
    ap.add_argument("--no-consumer", action="store_true",
                    help="SABOTAGE PROBE: replay with the ledger consumer dead, i.e. user turns "
                         "from the screen alone. Used by the counterfactual gate to prove the "
                         "harness goes RED without it; never a normal run.")
    ap.add_argument("--force-arm", action="store_true",
                    help="arm the direct-terminal door for the CLI under test even if the "
                         "product ships it disarmed (investigation; never the gate)")
    ap.add_argument("--consumer-only", action="store_true",
                    help="DISARM the screen-derived direct-terminal door for the CLI under test, "
                         "even if the product ships it armed, so the ledger consumer is the sole "
                         "identity source for terminal turns. The card's Phase 6 question.")
    ap.add_argument("--phase", type=int, default=0,
                    help="offset of the --every sampling. The live sweep has no privileged "
                         "phase, so a result that only holds at one offset holds nowhere.")
    args = ap.parse_args(argv)
    # --force-arm and --consumer-only both write CHAT_HISTORY_DIRECT_TERMINAL_KINDS, so together
    # the second assignment would silently win and the run would be labelled with an intent it did
    # not execute. Two contradictory intents; refuse rather than pick one.
    if getattr(args, "force_arm", False) and getattr(args, "consumer_only", False):
        ap.error("--force-arm and --consumer-only are contradictory: one arms the screen-derived "
                 "door, the other disarms it.")
    # --no-consumer kills the consumer; --consumer-only removes the other terminal lane. Together
    # they leave NO terminal identity source at all, and every missing turn would read as a defect
    # of the CLI rather than of the configuration.
    if getattr(args, "no_consumer", False) and getattr(args, "consumer_only", False):
        ap.error("--no-consumer with --consumer-only leaves no terminal identity source at all.")
    corpus = Path(args.corpus)
    corpus.mkdir(parents=True, exist_ok=True)
    fn = {"collect": collect, "analyse": analyse, "replay": replay, "pack": pack}[args.mode]
    kinds = args.cli or (
        [k for k in PROFILES
         if (corpus / k / "manifest.json").exists() or (corpus / f"{k}.corpus.json.gz").exists()]
        if args.mode != "collect" else list(PROFILES))
    rc = 0
    for kind in kinds:
        try:
            rc |= fn(kind, corpus, args)
        except Exception as exc:                                        # noqa: BLE001
            print(f"{kind}: {args.mode} raised {exc!r}", file=sys.stderr)
            rc |= 2
    return rc


if __name__ == "__main__":
    sys.exit(main())
