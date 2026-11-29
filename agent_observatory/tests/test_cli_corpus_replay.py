"""The three history streams, proven against each CLI's OWN live screens.

``test_ingress_simulator`` proves the mechanism on SCRIPTED screens, which is fast and covers
every runtime — but a scripted screen is one somebody wrote, and this whole area's defects come
from what the CLIs actually paint. That harness reported 13/13 for nine runtimes while a live
claude pane archived the model's own sentences as things the operator typed.

So this file replays a REAL corpus. ``scripts/cli_shape_rig.py collect`` drives one live pane per
CLI at production geometry (122x43) through one fixed protocol — a send-box "hi", the SAME "hi"
typed into the terminal, a snake game created / modified / deleted, and a long story — keeping
every distinct rendered screen. ``pack`` freezes that into the gzipped fixture beside this file,
and ``replay`` feeds it through the REAL archive sweep into the REAL three stores.

What the corpus proves that scripted screens cannot: the repeated "hi" arriving through two
different doors, one file's whole tool-call life (create, edit, delete), and every repaint tear
the CLI really produces while a reply streams.

KNOWN_LIMITS below names, per CLI, the checks that do NOT hold yet — each with the reason found in
its own corpus. They are ASSERTED to still fail, so a limitation cannot quietly persist after it
is fixed, and cannot quietly grow.
"""
from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parents[1]
_RIG = _PKG / "scripts" / "cli_shape_rig.py"
_CORPUS = Path(__file__).parent / "fixtures" / "cli_corpus"
_COVERAGE_DOC = _PKG / "docs" / "todo" / "CHAIN_PROPERTY_COVERAGE_2026-08-04.md"
#: The sanitized live chats the qwen record's numbers are RECOUNTED from. Committed, because a
#: measurement whose evidence lives in one machine's pane_logs is a citation: an audit swapped a
#: real chat id for chat_20990101_000000_deadbeef and every guard stayed green, and a /tmp wipe on
#: this host had already destroyed the matrix artifacts from those same runs.
#: Rebuild with `scripts/pack_live_evidence.py`.
_LIVE_EVIDENCE = _PKG / "tests" / "fixtures" / "live" / "qwen_growing_prefix_2026-08-04.json.gz"

#: cli -> {check name: why it does not hold}. Every entry is a documented finding from that CLI's
#: own corpus, not a waiver: the test fails if such a check starts PASSING (fix it, then delete the
#: entry) and fails if any check outside this map regresses.
#: The gate replays EVERY distinct captured frame — the strictest reading. The live sweep fires
#: every ~8 s and skips byte-identical captures, so it sees a SUBSET of these frames; passing here
#: therefore implies passing in production, while failing here can still mean "clean at the live
#: rate, leaky if the pane is sampled twice as often". Where that distinction matters it is spelled
#: out in the entry.
KNOWN_LIMITS: dict = {
    "grok": {
        "the snake file reached the code_history store":
            "grok DID use code-writing tools — tool_calls holds Write(snake_zq.py) and "
            "Edit(snake_zq.py) — but its code extractor reads the numbered preview rows, and at "
            "43 rows those scroll off before the sweep samples them. A grok feed question "
            "(scrollback vs visible screen), not an ingress one.",
    },
    "qwen": {
        "the snake file reached the code_history store":
            "NOT a defect of ours: qwen did the whole snake arc with SHELL commands — its "
            "corpus holds no WriteFile/Write row at all, only `Shell sed -i …`, `Shell rm …` and "
            "two REJECTED `x Edit` attempts. A shell edit renders no diff, so there is nothing "
            "for the code extractor to read; the calls themselves are all in tool_calls. Kept as "
            "a check rather than deleted because it is a real canary for the CLIs that DO use a "
            "code-writing tool.",
    },
}

#: RETIRED 2026-08-04 (train run 2026-08-04_0001), and this is the headline result of wiring the
#: ledger consumer into this rig — eight entries across FOUR CLIs, every one of them a
#: "the screen cannot express this" finding:
#:
#:   codex        "every step is a user turn, in order" + "the repeated 'hi' is TWO turns"
#:                — this build never paints the submitted prompt at all (65 captures, ZERO user
#:                  blocks). Nothing on screen to parse; the ledger has all six.
#:   antigravity  both — its parser keys repaint windows by prompt TEXT, so two identical prompts
#:                  collapsed into one window before the store ever saw them.
#:   grok         both — a one-turn-wide window carries no positional information, so the second
#:                  "hi" was byte-indistinguishable from a re-render of the first.
#:   claude       both — ships DISARMED for the screen door precisely because forcing it on
#:                  fabricates turns; with no screen lane there was no terminal turn at all.
#:
#: None of those was a store defect and none could be fixed in a parser: identity was simply not
#: present in the pixels. `scripts/cli_shape_rig.py` now replays each corpus through ptyd's REAL
#: InputLedger, fed from the MANIFEST STEPS, into the REAL ledger consumer — so the direct door
#: carries `direct_terminal#<seq>` and all four CLIs record six turns for six sends, including the
#: identical repeat, at every sampling phase.


def _rig():
    if str(_PKG) not in sys.path:
        sys.path.insert(0, str(_PKG))
    spec = importlib.util.spec_from_file_location("cli_shape_rig", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod          # register BEFORE exec (@dataclass resolves through it)
    spec.loader.exec_module(mod)
    return mod


def _corpora():
    return sorted(p.name.split(".")[0] for p in _CORPUS.glob("*.corpus.json.gz"))


@pytest.fixture(scope="module")
def rig():
    return _rig()


#: THE EIGHT THE CARD NAMES. Pinned as its own constant because it is the only statement in this
#: file of how much coverage is required, and every per-CLI test is
#: ``@pytest.mark.parametrize("cli", _corpora())`` — so a missing corpus does not FAIL those tests,
#: it DELETES them and the suite still reports green. Measured: dropping "grok" from the literal
#: left 43 passed, zero failures.
#:
#: That matters most at the moment it is most tempting. The eight-CLI re-collection is exactly
#: when a CLI will refuse to collect, and shrinking this set is a one-line green.
SUPPORTED_CLIS = frozenset({"claude", "codex", "opencode", "antigravity",
                            "hermes", "grok", "kimi", "qwen"})


def test_every_supported_cli_has_a_live_corpus():
    """The card names eight CLIs. A missing corpus is a missing proof, not a passing test."""
    missing = sorted(SUPPORTED_CLIS - set(_corpora()))
    assert not missing, (
        f"no packed corpus for {missing}. Every per-CLI test parametrises over the corpora that "
        f"EXIST, so a missing one silently removes its own cases instead of failing — the suite "
        f"would stay green while proving less.")
    assert len(SUPPORTED_CLIS) == 8, (
        f"SUPPORTED_CLIS now names {len(SUPPORTED_CLIS)} CLIs, not the card's eight. Removing one "
        f"is how a CLI that will not re-collect becomes a green suite; if the card's fleet really "
        f"changed, change the card first and say so in the log.")


#: Checks that may NEVER be allowlisted, for any CLI, at any sampling phase. A KNOWN_LIMITS entry
#: for one of these is rejected outright by ``test_known_limits_cannot_waive_a_required_check``.
#: The card's words: a user turn must be recorded once, with its source, and nothing the operator
#: did not write may ever be attributed to them. An omission is a documented loss; a FABRICATION
#: is the transcript lying, and no amount of documentation makes that acceptable.
#:
#: WIDENED 2026-08-04 to all FIVE categories the contract names non-waivable (acceptance item
#: 5: "missing-turn, identical-repeat, fabrication, growing-prefix, and stream-ownership").
#: It held only four, and the two it was missing — missing-turn and identical-repeat — were
#: precisely the two that KNOWN_LIMITS waived for HALF the fleet (codex, antigravity, grok,
#: claude). Widening was impossible while user identity came from the screen; it is possible
#: now because the corpus rig replays through the real input ledger and the real consumer, so
#: identity no longer depends on what the CLI chose to paint.
REQUIRED = (
    # missing-turn
    "every step is a user turn, in order",
    # identical-repeat
    "the repeated 'hi' is TWO turns, one per door",
    # fabrication
    "no user turn this run did not send",
    # growing-prefix
    "no growing-prefix assistant duplicates",
    # stream-ownership
    "the conversation carries no tool/code ROWS",
    # Provenance. Not one of the five, and never waivable either: a turn whose door is wrong is
    # a turn attributed to the wrong person. Checked at every door — the predecessor checked
    # `users[0]` only, and relabelling the other five changed nothing.
    "every step carries the provenance of the door it came through",
    # These three the rig has always EMITTED while appearing in neither list — non-waivable
    # only by accident, which is not the same as non-waivable. All eight CLIs pass them at
    # every row of the cadence matrix, so naming them costs nothing and closes the accident.
    "a chat file exists",
    "no assistant section repeats another verbatim",
    "tool calls reached the tool_calls store",
    # The harness's own liveness. A replay in which the consumer never ran is not a green
    # result, it is an unrun test — and that is exactly what this corpus was until 2026-08-04.
    "the ledger consumer ran and recorded turns",
)

#: The gate replays EVERY captured frame — the superset of what the live sweep (every ~8 s over a
#: ~2 s capture cadence) can ever see, so passing here implies passing in production. Sampling a
#: SUBSET is investigation, not a gate: it has a phase, and a result that holds at one offset holds
#: nowhere. ("claude is clean at production cadence" survived three of my own reports before the
#: auditor tried offset 2 and found it dirty — scripts/cli_shape_rig.py --every/--phase reproduce
#: that. The COUNT that used to sit in this sentence is now measured, not typed: see
#: ``_FORCE_ARMED_CLAUDE_TURNS`` below. It said "nine" for two passes while the command beside it
#: produced ten, and a number a reader can run is the worst kind to leave stale — they cannot tell
#: a regression from prose that rotted.)
_PHASES = (0,)

#: THE CADENCE MATRIX. Both rows are required and they measure different things:
#:
#:   | row                | setting                 | what it proves                        |
#:   |--------------------|-------------------------|---------------------------------------|
#:   | exhaustive         | every=1, phase=0        | every rendered frame is handled       |
#:   | production cadence | every=4, phases 0,1,2,3 | no privileged sampling offset         |
#:
#: ``--phase`` is the OFFSET OF THE ``--every`` SAMPLING. At ``every=1`` every offset selects the
#: same sequence, so widening ``_PHASES`` while leaving ``every=1`` runs four identical passes —
#: it would look like a 4x stronger gate and be a no-op. ``test_widening_phases_at_every_1_is_a_
#: no_op`` executes that claim rather than asserting the comment.
PRODUCTION_EVERY = 4
PRODUCTION_PHASES = (0, 1, 2, 3)

#: (cli, check) pairs whose PRODUCTION-CADENCE row does not hold yet. Keyed on the CHECK, not
#: the CLI: the first version xfailed the whole parametrised case, so kimi's entire row — four
#: offsets x eleven checks — went unverified and any other kimi regression hid behind the
#: expected failure. Now 43 of kimi's 44 checks are gated normally and the one that fails is
#: asserted to STILL fail, so fixing it turns the suite red until the entry is deleted.
#:
#: This is NOT a KNOWN_LIMITS waiver and must never become one: growing-prefix is one of the
#: five non-waivable categories. It is a recorded, still-open defect carrying its measurement.
#:
#: EMPTY SINCE 2026-08-09, and that is a record, not an oversight. kimi's growing-prefix entry —
#: "phase 1 ONLY (2 duplicates; phases 0/2/3 clean)" — was FIXED by the pos_base alignment in
#: store.sync_messages (run 2026-08-04_0001): the consumer writes the newest user turn before
#: the screen shows it, the suffix anchor then read 0 and `base = len(stored)` double-counted
#: the still-visible stored turns, handing a growing reply a shifted position so
#: replace-on-grow never fired. The assistant position now derives from the best contiguous
#: alignment of the visible user sequence against the stored one. Measured after the fix:
#: shipped kimi is clean at every=4 phases 0, 1, 2 AND 3; the entry came out per its own
#: staleness rule rather than being left to hide the next regression behind.
PRODUCTION_CADENCE_OPEN = {}


#: (cli, check) -> a defect MEASURED LIVE that NO OFFLINE GATE CAN CURRENTLY SEE.
#:
#: WHY THIS EXISTS AS A SEPARATE STRUCTURE, and it took an audit to get here. qwen's live
#: growing-prefix was first written as PROSE inside kimi's ``PRODUCTION_CADENCE_OPEN`` value.
#: The gate reads that mapping BY KEY only, so an auditor deleted the entire qwen paragraph at
#: runtime and all 28 tests still passed. A record no test can lose is the only kind worth
#: having; a paragraph inside another entry's string is a comment with extra steps.
#:
#: KEYING IT INTO ``PRODUCTION_CADENCE_OPEN`` DOES NOT WORK EITHER, and that is the honest
#: reason it ended up as prose in the first place. That map's staleness assert requires every
#: keyed entry to be still FAILING at some offset, or it fails as stale — and qwen's
#: growing-prefix does not fail offline at any offset, because the harness cannot express it.
#: So a naive key would fail on arrival, and the fix would look like the defect being gone.
#:
#: WHAT GUARDS A LIVE-ONLY RECORD, then? Not the defect — the offline gate cannot see it. The
#: BLOCKERS: each entry names the specific harness limitations that make it invisible, and
#: ``test_live_only_blockers_still_hold`` asserts every one of them is STILL TRUE. The moment
#: somebody wires the scrollback stub or widens the growing-prefix formula, the corresponding
#: blocker stops holding, this test fails, and the failure says: re-measure qwen, and if it is
#: now detectable offline move it into PRODUCTION_CADENCE_OPEN where the ordinary staleness
#: rules apply. That is a record that cannot rot in either direction.
LIVE_ONLY_OPEN = {
    ("qwen", "no growing-prefix assistant duplicates"): {
        "status": "open",
        "observed": "2026-08-04",
        "runs": 5,
        "observers": 2,
        #: The durable chats the counts below were taken from, so the next person re-derives them
        #: instead of trusting them. They live in `pane_logs/chat_history/` on the machine that
        #: ran them and are NOT committed — which is exactly why the counts are structured here.
        "chats": ("chat_20260804_140155_5e939fac", "chat_20260804_145127_ee10eddb",
                  "chat_20260804_153156_4dd8f62e", "chat_20260804_154136_cade54cb",
                  "chat_20260804_161120_cf819469"),
        #: EXACT, and every one of these is a recount done on 2026-08-04 across all five chats
        #: rather than a remembered figure. Adjacent pairs are the stable finding: 2 on 5 of 5.
        "adjacent_pairs": 2,
        "all_pairs_range": (2, 4),
        "non_adjacent_range": (0, 2),
        "cause": "the assistant turn position is `base + user_seen`, derived from the VISIBLE "
                 "WINDOW's geometry in store.sync_messages, so a partial and its completion can "
                 "resolve to different positions and replace-on-grow never fires",
        #: NOT a fact. The mechanism above is DIAGNOSED for kimi, whose defect reproduces offline
        #: and was traced there; for qwen it is inferred from the identical shape and has never
        #: been instrumented, because the only environment that shows the defect is a live pane.
        #: An earlier version of this entry stated it as "same mechanism as kimi" flat, and an
        #: audit was right to call that out: a hypothesis recorded as a finding is how a plausible
        #: cause survives the fix that would have falsified it.
        "cause_status": "hypothesis",
        "measured":
            "LIVE through V2 on 2026-08-04: five completed journeys on qwen by two people "
            "(three mine, two the auditor's), plus one aborted run with a single assistant "
            "section that is not counted. ADJACENT growing-prefix pairs = 2 on every one of the "
            "five — that is the stable finding. ALL-PAIRS is 2 to 4 (2 once, 3 three times, 4 "
            "once) and NON-ADJACENT pairs run 0 to 2, because how many sections a pane produces "
            "depends on its timing. Two earlier versions of this record were falsified by a "
            "recount and both are worth remembering: it first claimed all-pairs was 3 'every "
            "run', then 3-or-4; the run that returned 2 with zero non-adjacent pairs was already "
            "on disk when the second claim was written. Also reproduced on both people's runs: a "
            "CONCLUSIVE re-sweep failure on qwen (pane idle, durable bytes still grew) while "
            "opencode's was clean — the assistant lane writing with no input to justify it.",
        "repro":
            "start V2, then `scripts/live_matrix.py --cli qwen`; the run prints its chat_id. "
            "Count with the same startswith test the rig uses, over the assistant sections of "
            "`pane_logs/chat_history/<chat_id>.md`: adjacent is `asst[i].startswith(asst[i-1])` "
            "for i in 1..n, all-pairs is the same test over every i<j.",
        #: One of the two was RETIRED on 2026-08-06 — see LIVE_ONLY_BLOCKERS_RETIRED. The other
        #: still holds, so this record is still live-only and still cannot be closed offline.
        "blocked_offline_by": ("rig_capture_stub_is_scrollback_blind",),
    },
}

#: entry key -> the EXACT set of blockers that entry is expected to carry.
#:
#: DELIBERATELY REDUNDANT with each entry's own ``blocked_offline_by``, and the redundancy is the
#: whole mechanism. An audit removed one blocker NAME from the tuple — not its predicate — and got
#: 32 passed, zero failures: the tests iterated whatever was listed, so a shorter list simply meant
#: less checking. That matters here more than anywhere else, because the intended trigger is
#: "somebody wires the scrollback -> the predicate stops holding -> the test fails -> re-measure",
#: and the person who hits that failure is the person doing the wiring. The one-line way to make it
#: green was to delete the name. Now the set is pinned from outside the entry, in both directions.
LIVE_ONLY_EXPECTED_BLOCKERS = {
    ("qwen", "no growing-prefix assistant duplicates"): frozenset({
        "rig_capture_stub_is_scrollback_blind"}),
}

#: The vocabularies, so a typo cannot invent a status that nothing checks.
_LIVE_ONLY_STATUS = ("open",)
_LIVE_ONLY_CAUSE_STATUS = ("hypothesis", "diagnosed")

#: The coverage document must carry the SAME numbers as the record above. Built from the entry so
#: the two cannot drift: they already had, and an audit caught it — the document said "THREE
#: growing-prefix pairs" while the record said three or four, and a recount says the honest range
#: is 2 to 4. A number that appears in two places and is maintained in one is a number that is
#: wrong in the other.
def _coverage_sentence(entry) -> str:
    lo, hi = entry["all_pairs_range"]
    return (f"{entry['adjacent_pairs']} adjacent growing-prefix pairs on every one of "
            f"{entry['runs']} live runs, all-pairs {lo} to {hi}")


#: WHAT WIRING THE SCROLLBACK STUB WOULD COST, per CLI — the DELTA against the blind stub, so a
#: standing waiver is never counted as something the wiring caused.
#:
#: WHY THIS IS A RECORD AND NOT A COMMENT. The rig carried these numbers in prose, measured
#: 2026-08-04. Re-measured at HEAD on 2026-08-06, three of its five rows were wrong and one
#: attribution was backwards. A cost estimate that nothing re-derives decays exactly like every
#: other unexecuted claim this run has had to correct.
#:
#: AND THEN THE RECORD WAS WRONG TOO, WHICH IS WORTH MORE THAN THE NUMBERS. The first
#: re-measurement modelled `capture(scrollback=N)` as "the last N rows of history". It is not:
#: `capture` reads `scrollback` in ONE place — `render = "strip" if scrollback is not None else
#: "screen"` — and never looks at the value. `scrollback=1` and `scrollback=400` are the same
#: call. The N-row model came from `config.LIVE_PANE_SCROLLBACK`'s pre-ptyd-era comment rather than
#: from the function, and it was wrong in both directions at once: at N=1 it invented antigravity's
#: entire row, and at N=400 it overstated kimi's by a factor of six. The semantics are now pinned
#: by tests/test_capture_scrollback_semantics.py, which is what "re-derivable" has to mean —
#: derivable from the CODE, not from a comment that was true under a different terminal.
#:
#: METHOD: `_replay_checks(rig, cli, every=1, phase=0)` with `m.holo.capture` answering every
#: non-None `scrollback` with the frames replayed so far, UNCAPPED; measured twice, once with the
#: blind stub and once wired, and differenced.
SCROLLBACK_WIRING_COST = {
    "measured": "2026-08-06",
    "was_measured": "2026-08-04",
    #: One check, on three CLIs. Every line is in REQUIRED — see the test below, which asserts ALL
    #: rather than ANY, because "each needs its own diagnosis first" is a claim about all of them.
    #: The rig's OWN head, verbatim through "(a adjacent, b non-adjacent)" — those numbers are
    #: compared against a replay. The example pairs after the colon are illustration and are NOT
    #: graded, which is said out loud because the previous rows carried a HAND-ABBREVIATED head
    #: ("1 (1 adjacent)" where the rig writes "1 (1 adjacent, 0 non-adjacent)") and an
    #: abbreviation is where a number starts drifting from the thing it names.
    "delta": {
        "hermes": ("no growing-prefix assistant duplicates — 1 (1 adjacent, 0 non-adjacent): "
                   "asst[6]/[7] 1934->6464",),
        "kimi": ("no growing-prefix assistant duplicates — 13 (3 adjacent, 10 non-adjacent): "
                 "asst[2]/[3] 121->150, asst[2]/[4] 121->187, ...",),
        "qwen": ("no growing-prefix assistant duplicates — 1 (1 adjacent, 0 non-adjacent): "
                 "asst[6]/[7] 8->324",),
    },
    #: CLIs the wiring changes NOTHING for. Named rather than left implicit: "three CLIs are
    #: affected" and "these five are not" are different claims, and only the second one can be
    #: falsified by a later run. antigravity is here BECAUSE of the correction above — under the
    #: capped model it was the worst-affected CLI in the record, and it is not affected at all.
    "unchanged": ("antigravity", "claude", "codex", "grok", "opencode"),
    #: Failures that are ALREADY there with the stub blind. Attributing a standing failure to a
    #: change you are considering is how a change gets talked out of being made.
    "baseline_not_caused_by_wiring": {
        "grok": ("the snake file reached the code_history store",),
        "qwen": ("the snake file reached the code_history store",),
    },
    #: WHAT MOVED AND WHY, so the decay is visible rather than just corrected.
    "drift_since_2026_08_04": (
        "kimi growing-prefix 8 -> 17 pairs; the count is over ALL PAIRS now, not neighbours "
        "(the 17's own shape was superseded twice since — see drift_since_2026_08_06)",
        "hermes growing-prefix 2 -> 1",
        "qwen growing-prefix 1 -> 1, and its tool_calls failure was the capped model's, not the "
        "wiring's",
        "antigravity's two checks were entirely the capped model's: it is NOT affected",
        "the leak rows the old estimate carried (qwen 34->66, kimi 0->12) do not appear at all: "
        "the chain-integrity router closed that category in between, and STREAM_OWNERSHIP_CLOSED "
        "records it",
        "qwen code_history moved from 'caused by wiring' to 'baseline' — it was never the "
        "wiring's",
    ),
    "drift_since_2026_08_06": (
        "kimi growing-prefix 17 -> 13 (3 adjacent, 10 non-adjacent), 25 -> 23 sections, four "
        "clusters -> three: the (9, 1, (148, 456)) cluster is GONE — healed, with kimi's "
        "production-cadence entry, by the pos_base alignment in store.sync_messages "
        "(2026-08-09, run 2026-08-04_0001). The remaining clusters are repaint-divergent "
        "captures, the shape a position anchor cannot repair (see WIRING_REPAINT_RUN).",
    ),
    #: WHAT TO SETTLE BEFORE THE WIRING CAN BE GRADED. The previous version named qwen's
    #: one-character asst[5]/[6] 1->756 as the first thing to diagnose. THAT PAIR DOES NOT EXIST:
    #: it was the capped model's, and the designated next diagnosis was chasing the stub. Left in
    #: as a line rather than deleted, because a record that silently drops its own wrong entry
    #: teaches the next reader nothing about how it got there.
    "constraints": (
        "kimi's count is a PAIR count, not a defect count — the figure itself is in the delta "
        "row, which is graded, and the replies behind it are in WIRING_GROWTH_CLUSTERS, which is "
        "re-derived. One reply stored at k growth stages yields up to k(k-1)/2 pairs, so the "
        "count is a handful of replies. A record that quotes it as defects would be wrong in the "
        "direction that gets a real finding dismissed as noise — which is why this sentence "
        "makes the point and CITES the numbers instead of restating them: the restatement was "
        "ungraded prose sitting beside a graded copy, and an audit edited it freely.",
        "RETIRED 2026-08-06, and it was never real: 'qwen's asst[5]/[6] is a ONE-CHARACTER prefix "
        "growing to 756, and it decides whether qwen's offline count is 2 or 1'. That pair is an "
        "artifact of the capped model. The surviving qwen pair is asst[6]/[7] 8->324, which "
        "clears every bar and needs no adjudication.",
        "Three CLIs, one check, and it is the SAME check on all three — growing-prefix. That is "
        "one diagnosis with three instances rather than three problems, and it is the mechanism "
        "whose kimi PRODUCTION-CADENCE row was retired on 2026-08-09, when the window-derived "
        "`pos` was aligned to the stored sequence: the wired replay's pairs below are the same "
        "defect class, still open there.",
        "Every pair the wiring exposes is a reply captured at successive growth stages and "
        "stored as separate sections — the shape kimi's retired production-cadence entry "
        "diagnosed. The STRUCTURE is in WIRING_GROWTH_CLUSTERS below and is re-derived by the "
        "suite; it is not repeated here, because the first version of this sentence was "
        "hand-entered prose labelled MEASURED and was wrong in every number but one.",
        "WHAT IS STILL A HYPOTHESIS, said before anybody records it as a finding: the MECHANISM "
        "is traced only for kimi. For hermes and qwen the growth-stage shape is measured and the "
        "window-derived `pos` is inferred from it. Their entries must carry "
        "`cause_status: hypothesis` when they are written, exactly as qwen's LIVE_ONLY_OPEN entry "
        "does today and for the same reason.",
    ),
    #: WHICH ROWS THE SUITE RE-DERIVES, rather than leaving it to whoever greps the tests.
    #: qwen,
    #: kimi and antigravity are measured on every run; hermes is not, at ~7x qwen's cost for the
    #: only row unchanged across both measurements. Named here because a bounded coverage that
    #: does not say what it dropped reads as complete — which is how kimi went unlisted once.
    "re_derived_by_the_suite": ("qwen", "kimi", "antigravity"),
    "not_re_derived": {"hermes": "the slowest of the three by an order of magnitude — see "
                                 "WIRING_REPLAY_SECONDS — and its row is the only one that did "
                                 "not move between the two measurements"},
    #: WHY IT IS WORTH DOING ANYWAY, stated so the cost is not the only thing recorded.
    "payoff": (
        "qwen's growing-prefix defect REPRODUCES OFFLINE with the scrollback wired. The "
        "LIVE_ONLY_OPEN entry records its cause as `cause_status: hypothesis` precisely because "
        "'the only environment that shows the defect is a live pane'. That stops being true the "
        "moment this is wired, which is what turns the qwen mechanism from inferred into "
        "traceable — and it is the last blocker on that record."),
}


#: What kimi's longest reply actually looks like in the capture stream, measured on a wired
#: replay: the section range it occupies, its lengths, and how many ADJACENT pairs in that range
#: are exact prefixes of the next.
#:
#: WHY IT MATTERS MORE THAN THE CLUSTER COUNT. The open question this record carried for three
#: passes was whether `asst[18] -> asst[22]`, four sections apart, is the window-derived `pos` at
#: all or a different defect wearing the same check name. Measured, it is neither: the run is
#: THIRTEEN captures of the SAME reply, and only ONE adjacent pair in it is an exact prefix of the
#: next. The others DIVERGE partway — the pane re-renders the reply rather than only extending it,
#: and a later capture can be SHORTER than an earlier one.
#:
#: THE BOUNDARY IS DERIVED, NOT CHOSEN, and the first version of it was chosen. It said ELEVEN
#: captures, asst[14..24], on the evidence that all eleven "share their opening 200 characters" —
#: a threshold nothing derives, and a test that asserted the members share a head, which any
#: subset satisfies. An audit measured that the section one before the chosen start shared 371
#: characters of the chosen first member — more than the tail members then shared among
#: themselves (314, 2026-08-06, indices from that day's replay) — and that the head is
#: partly the ECHOED USER PROMPT, so "shares 200 characters" was partly evidence of "follows the
#: same user turn". The 371 re-measures exactly at today's indices (asst[11] into asst[12]);
#: the 314 does not and stays as the dated figure it is.
#:
#: So membership is the prompt line itself: the maximal CONSECUTIVE block of sections beginning
#: with the same echoed prompt. That is derivable rather than picked, and it makes the boundary
#: the measurement instead of the selection. Under it the run is asst[10..22] — re-measured
#: 2026-08-09: the pos_base fix healed two duplicate sections EARLIER in the file, so the same
#: thirteen captures moved two positions down with their lens unchanged.
#:
#: AND THAT CRITERION ALONE GRADES THE WRONG CLAIM, which an audit caught immediately: every
#: capture of a TURN begins with its prompt echo whether the model produced one reply or two, so
#: the boundary rule cannot tell one reply from two — and "one reply" is precisely what a
#: repainting pane makes worth asserting. The evidence for the stronger claim was already in the
#: data and simply not read: all thirteen members share 121 characters, which is 65 characters of
#: REPLY TEXT past the 56-character echo. `shared_prefix` records it and the test derives it, so
#: the record's central sentence is a measurement rather than an inference.
#:
#: Three consequences for the entries the wiring needs:
#:   * The two clusters are one reply. "A second substantial instance" and "a different shape
#:     again" were both wrong, and both were mine.
#:   * The pair count understates the defect by more than the k(k-1)/2 caution said: THIRTEEN
#:     sections of one reply yield six pairs, because the growing-prefix rule can only link the
#:     pairs where an exact prefix survives the repaint. asst[12] and asst[13] contribute none.
#:   * "A partial and its completion" is not the whole mechanism. A divergent re-render cannot be
#:     fixed by resolving positions correctly, because the later capture does not START WITH the
#:     earlier one — so replace-on-grow would not fire even with a ledger-anchored `pos`.
#:     THAT LAST ONE IS AN INFERENCE, not a measurement, and carries the same hypothesis label the
#:     hermes and qwen mechanisms will: the divergence is measured, what it implies for a fix that
#:     does not exist yet is reasoning. It is recorded before the entries are written because they
#:     were going to be written from a version that is wrong.
#: ALL THREE CLIs THE WIRING AFFECTS, and they are THREE DIFFERENT SHAPES. The record covered
#: kimi and its accounting could not notice the absence — emptying it left the test green, because
#: it asserted "every CLI present is a real delta row" and never "every delta row is present or
#: explained". Both sibling records close that with a set equality; this one did not, while
#: reading as "the repaint analysis".
#:
#: TWO FIELDS, because two different standards of evidence were being carried under one name.
#:
#: `chain_shape` is DERIVED from the capture stream and asserted on a replay:
#:   kimi     REPAINT  — thirteen captures, one adjacent exact prefix in twelve, non-monotone.
#:   hermes   MONOTONE — exactly one maximal exact-prefix chain in the replay, every step longer.
#:   qwen     MONOTONE — the same, now asst[4..5] after whole-canvas repaint reduction.
#: So the derivable split is two ways, not three, and kimi is the odd one.
#:
#: `increment_reading` is a JUDGEMENT — what a person sees when they read the text the later
#: section adds — and it is labelled one because THE PRODUCT CANNOT MAKE THIS DISTINCTION.
#: Measured 2026-08-06: `chain.route_output` over qwen's increment returns a single `assistant`
#: span of 3 rows, and `chain.classify_row` calls every row of both increments `assistant`.
#:   hermes' increment opens "In her second winter, Mara found Holst's logbooks..." — story prose.
#:   qwen's opens "Failed to edit, 0 occurrences found for old_string in /tmp/..." — a tool result.
#: An earlier version recorded those as `shape: growth` and `shape: tool-append`, asserted only
#: that the three labels DIFFER — the record graded against itself, which catches a relabel and
#: cannot catch a wrong label — and the one CLI actually re-derived was qwen, checked against the
#: definition of `growth`, which a tool result appended to a reply satisfies.
#:
#: AND THE GAP IS THE FINDING. A tool result is sitting in the conversation and the chain stage
#: that exists to take it out does not see it. That is why qwen's row may not be a growing-prefix
#: defect at all, and it is a stream-ownership question rather than a wiring one.
#:
#: "ONE DIAGNOSIS WITH THREE INSTANCES" still does not survive, and it was mine, written twice:
#: only hermes matches the window-derived `pos` story cleanly. What each shape implies about a fix
#: is inference and carries the hypothesis label.
#:
#: `prompt_chars`/`shared_prefix` are kimi's criterion — it echoes the user prompt into the
#: assistant section and the other two do not, which is itself a per-CLI rendering difference.
#: For hermes and qwen the run is derived instead as the maximal exact-prefix chain, and there is
#: exactly one in each replay, so it is not a selection either.
WIRING_REPAINT_RUN = {
    "measured": "2026-08-17",
    "kimi": {"chain_shape": "repaint", "sections": (10, 22), "adjacent_exact_prefixes": 1,
             "prompt_chars": 56, "shared_prefix": 121,
             "lens": (354, 581, 622, 1056, 1232, 1385, 1666, 1770, 3071, 2014, 2287, 2501, 6345)},
    "hermes": {"chain_shape": "monotone", "sections": (6, 7), "adjacent_exact_prefixes": 1,
               "lens": (1934, 6464),
               "increment_reading": "prose continuing the story",
               "increment_first_row": "In her second winter, Mara found Holst's logbooks"},
    "qwen": {"chain_shape": "monotone", "sections": (4, 5), "adjacent_exact_prefixes": 1,
             "lens": (8, 324),
             "increment_reading": "a tool result",
             "increment_first_row": "Failed to edit, 0 occurrences found for old_string"},
    #: qwen is cheap and is the shape that most needs re-checking; hermes costs what
    #: WIRING_REPLAY_SECONDS says, for a two-section chain that has not moved.
    "re_derived_by_the_suite": ("kimi", "qwen"),
    "not_re_derived": {"hermes": "the slowest of the three by an order of magnitude — see "
                                 "WIRING_REPLAY_SECONDS — for a chain of two sections whose "
                                 "shape has not changed across measurements"},
}


#: How long ONE wired replay of each CLI takes, as (low, high) whole seconds. The blind half is
#: under a second for all three, so a blind+wired pair is this plus noise.
#:
#: ONE NUMBER, BECAUSE TWO RECORDS DESCRIBING THE SAME MEASUREMENT DISAGREED BY A FACTOR OF TWO.
#: The delta record's rationale said "~35s per blind+wired pair" and the growth record's said
#: "~18s for the wired replay alone" — the same measurement, restated by hand in two places, and
#: the newer one was the wrong one. Both rationales cite this now instead of carrying a figure,
#: which is the same fix as sharing a scan: a number maintained in one place cannot be wrong in
#: the other.
#:
#: RANGES, NOT POINTS, because it is wall-clock on a shared host: hermes came in at 34.6s, 35.8s
#: (both the auditor) and 43.9s (mine) — three runs by two people, ALL ON 2026-08-06. The first
#: version of this line dated the 34.6s to 2026-08-05; it was taken at audit pass 51, logged
#: 2026-08-06T10:11 against commit 96e38bb, authored 2026-08-06 09:55. So the line implied a day
#: of spread that did not happen, in the one record whose whole point is that a measurement must
#: say when it was taken. The auditor filed it against their own number.
#:
#: A single figure with a `~` in front of it is how a 2x gap looked defensible for two passes.
WIRING_REPLAY_SECONDS = {
    "measured": "2026-08-06",
    "wired": {"hermes": (34, 44), "kimi": (9, 11), "qwen": (3, 5)},
}


#: The growth-stage structure the scrollback wiring exposes, per CLI: one entry per GROWING REPLY
#: (a connected component of the pair graph), as (first section index, pairs it contributes,
#: (first length, last length)).
#:
#: WHY THIS IS A RECORD AND NOT A SENTENCE. The first version of this measurement was prose in
#: `constraints`, labelled "MEASURED 2026-08-06, not inferred" — and it was inferred. The rig
#: truncates its own detail line at four pairs; I read those four, saw asst[2] growing through
#: 150, 187, 390, 429, and wrote "SIX stages of ONE reply, which is where its 17 pairs come
#: from... roughly two replies". An audit spied on the rig's own `_growing_prefix_pairs` and found
#: FOUR growing replies contributing 10 + 1 + 5 + 1, and that the six-stage cluster yields 10
#: rather than the k(k-1)/2 = 15 the sentence asserted, because the non-adjacent bar rejects five
#: of its own pairs. The conclusion survived — four replies is still not seventeen defects — but
#: the mechanism did not, and the mechanism is what the three PRODUCTION_CADENCE_OPEN entries get
#: written from — and they are written from the TUPLES below, restated nowhere, including here,
#: because a `#:` block is the one surface the record's own scope check cannot reach: it walks
#: DATA, and a comment is not data.
#:
#: AND THE CLUSTER BOUNDARY IS AN ARTEFACT, measured 2026-08-06 and recorded in
#: WIRING_REPAINT_RUN. An earlier version of this comment called kimi's second cluster "a
#: different shape again that may not be the window-derived `pos` at all", and its first "a
#: second substantial instance". Both were wrong and both were mine: the run — asst[10..22] as
#: of 2026-08-09, re-based when the pos_base fix healed two earlier sections — is thirteen
#: captures of ONE reply, and the split is what the prefix rule does to them rather than
#: anything the pane did.
#:
#: So it is graded the way the delta rows are, on the same replay.
WIRING_GROWTH_CLUSTERS = {
    "measured": "2026-08-17",
    "clusters": {
        "hermes": ((6, 1, (1934, 6464)),),
        "kimi": ((2, 7, (121, 466)), (12, 5, (622, 1770)), (18, 1, (3071, 6345))),
        "qwen": ((4, 1, (8, 324)),),
    },
    #: Same split and the same reason as the delta rows: hermes is ~7x the cost of qwen for the
    #: row least likely to move, and it is one pair.
    "re_derived_by_the_suite": ("kimi", "qwen"),
    "not_re_derived": {"hermes": "the slowest of the three by an order of magnitude — see "
                                 "WIRING_REPLAY_SECONDS — for a structure that is a single "
                                 "adjacent pair and has not moved across three measurements"},
}


#: blocker name -> (date retired, what changed, what the RETIREMENT is worth).
#:
#: A blocker that is simply deleted leaves no trace that it was ever true, and the next person
#: reading a shorter list cannot tell "fixed" from "quietly dropped" — which is the exact hole an
#: audit found in LIVE_ONLY_EXPECTED_BLOCKERS, where removing a NAME made 32 tests pass. So a
#: retirement is a record, and the test below asserts a retired name appears in NO live entry.
LIVE_ONLY_BLOCKERS_RETIRED = {
    "rig_growing_prefix_formula_is_adjacent_only": (
        "2026-08-06",
        "the rig compared only ADJACENT assistant sections (`asst[i]` vs `asst[i-1]`), so a "
        "non-adjacent growing-prefix pair was invisible to it however deep the capture went. "
        "`_growing_prefix_pairs` now compares every i<j.",
        "WHAT IT IS AND IS NOT WORTH. On the eight OFFLINE corpora it found nothing new: its one "
        "non-adjacent hit was a coincidence — claude's section 15 is the literal text '13', "
        "prefixing an unrelated section four places later — and I nearly recorded it as a defect. "
        "On the COMMITTED LIVE EVIDENCE it does what the retirement claims: run over the five "
        "packed chats it returns non-adjacent pairs 0..2, reproducing the recorded range, where "
        "the neighbours-only formula returns 0 on all five. That is asserted by "
        "test_the_recorded_ranges_come_out_of_the_rig_on_the_committed_chats — and its absence "
        "is how a bar that excluded every one of those pairs shipped green for a pass. The qwen "
        "finding now has ONE blocker between it and an offline gate instead of two."),
}


#: blocker name -> (what it means, predicate over the rig's SOURCE that is True while it holds).
#: Source-level on purpose: these are facts about the harness's shape, and a behavioural probe
#: would have to reproduce the defect to check them, which is precisely what cannot be done yet.
LIVE_ONLY_BLOCKERS = {
    "rig_capture_stub_is_scrollback_blind": (
        "the replay's capture stub swallows the `scrollback=` kwarg and answers with the 43-row "
        "visible screen, while runtime/loops.py passes scrollback=LIVE_PANE_SCROLLBACK for the "
        "kinds enumerated in docs/architecture/CAPTURE_PATH_AND_TEARING.md — which selects the "
        "strip render of the whole ring (the value is inert — capture reads only whether it is "
        "None). The set is NOT restated here: the CLIs whose replay actually moves when the stub "
        "is wired are the measured SCROLLBACK_WIRING_COST delta, which is a different question "
        "from which kinds the call site passes it to",
        lambda src: "m.holo.capture = lambda addr, **kw: _capture_model(cur, **kw)" in src
        and "def _capture_model" in src),
}


#: (cli, check) -> the MEASURED failure, for a REQUIRED check that a real product defect is
#: currently failing at every cadence. Not a waiver and structurally cannot become one: the entry
#: records the exact count, the count is asserted to still be that count, and a CLI listed here
#: that starts passing turns the suite red until its entry is deleted. A waiver hides a defect;
#: this pins one so that any movement — better or worse — is a test failure.
#:
#: EMPTY BECAUSE THE DEFECT WAS FIXED, on 2026-08-04, and the three entries that were here left it
#: through the front door: the check they were failing now PASSES, so the map's own rule ("a CLI
#: listed here that starts passing turns the suite red until its entry is deleted") required their
#: removal. What they are now is ``STREAM_OWNERSHIP_CLOSED`` below, which pins the fix at least as
#: hard as this pinned the defect. An empty map satisfies every "for each entry…" loop vacuously,
#: so nothing is left guarding the emptiness — that is the closed record's job.
STREAM_OWNERSHIP_OPEN: dict = {}

#: (cli, check) -> a defect the check CANNOT SEE. Not "failing" — the check PASSES, and the
#: product is wrong anyway.
#:
#: WHY IT NEEDS ITS OWN STRUCTURE. ``STREAM_OWNERSHIP_OPEN``'s contract is "a REQUIRED check that
#: a real product defect is currently failing", and its rule is that an entry which starts passing
#: turns the suite red until it is deleted. This one is passing on arrival, so it would break that
#: map's own rule on the day it was added. ``STREAM_OWNERSHIP_CLOSED`` is worse: it reads as
#: "qwen's ownership is done".
#:
#: MEASURED 2026-08-06 in the SHIPPED configuration — blind capture model, no wiring — an audit
#: found and I reproduced: qwen's durable markdown carries, as its own assistant turn,
#:
#:     Failed to edit, 0 occurrences found for old_string in /tmp/.../snake_zq.py. No edits made.
#:
#: a TOOL RESULT stored as conversation, while "the conversation carries no tool/code ROWS" passes
#: and "tool calls reached the tool_calls store" passes too. The check reads the same 95 markdown
#: lines and calls `is_tool_or_code_row` on each; on that line it returns False. A control on the
#: same call shows the check is alive: a gutter tool row, a shell command and a numbered diff line
#: are all True.
#:
#: IT IS BLIND BY VOCABULARY, not by accident. ``chain._RULES`` is a fixed list of shapes and a row
#: is seen if and only if it matches one. So the 34 rows ``STREAM_OWNERSHIP_CLOSED`` names really
#: are closed and that entry is not lying about what it measures; what was wrong is the conclusion
#: resting on it, and that conclusion was mine.
#:
#: THE CLASS IS A MISSING VOCABULARY ENTRY, measured 2026-08-06 by executing the classifier. THREE
#: KINDS OF KEY sit in that rule list — rendered FURNITURE (a gutter glyph, a `$` prompt), bare
#: WORDS (`Command executed successfully.`, a `pre_tool_use` hook name, `Wrote N lines`,
#: `diff --git`), and numeric or sign SHAPE (a leading `+`/`-`, digits in a column, a `(+n -m)`
#: tally). Both live instances match none of the three:
#:     "$ rm -f /tmp/ws/snake_zq.py && rm -rf /tmp/ws/__pycache__"   -> tool       furniture
#:     "  ⏺ Bash(rm -rf /tmp/ws/__pycache__)"                        -> tool       furniture
#:     "  ⎿ Failed to edit, 0 occurrences found for old_string in …" -> tool       furniture
#:     "Command executed successfully."                              -> tool       words, no glyph
#:     "Wrote 42 lines to /tmp/ws/snake_zq.py"                       -> tool       words
#:     "diff --git a/snake_zq.py b/snake_zq.py"                      -> code       words
#:     "+import curses"                                              -> code       shape
#:     "    12  snake_zq.py"                                         -> code       shape
#:     "rm -f /tmp/ws/snake_zq.py && rm -rf /tmp/ws/__pycache__"     -> ASSISTANT  no key
#:     "Failed to edit, 0 occurrences found for old_string in …"     -> ASSISTANT  no key
#: Row 3 is qwen's exact leak under a gutter it does not paint, and it is SEEN; row 9 is claude's
#: command with its prompt removed, and it is not. So the tearing that mangled claude's text is a
#: second defect rather than the cause, and NEITHER leak is a limit on the detector's reach —
#: each is a shape nobody listed. Graded below by ``_KEYED_ON_FURNITURE``, ``_KEYED_ON_WORDS`` and
#: ``_KEYED_ON_SHAPE``, which fail if any key stops working.
#:
#: THE THIRD KEY WAS MISSING FROM THIS RECORD FOR A COMMIT, and an audit named the cost precisely:
#: furniture and words are bounded by a vocabulary you can read off the rule table, and the SHAPE
#: rules are the only ones with an unbounded surface. Both of this run's content-destroying bugs
#: are in that category — the `{2,}` bullet bound, and the unanchored `(+1 -1)` tally this record
#: pinned as evidence of health while it was deleting a sentence of model prose. A class statement
#: whose job is to say where to work was pointing away from the only place it can go badly wrong.
#:
#: WHAT THIS RECORD SAID FIRST, AND WHY IT WAS WRONG. It called the class PREFIX-DEPENDENCE — "the
#: detector recognises tool material by its rendered prefix … so anything that reaches the
#: conversation without one is unseen, WHATEVER IT SAYS". An audit falsified that from the rule
#: table it was describing: ten rows carrying no glyph and no prompt are seen on their words alone.
#: The four measurements under the sentence were each correct; the sentence reached past them. It
#: is worth a commit because a class statement is what tells the next person where to work — "no
#: prefix ⇒ unseen" points at prefix handling and implies a category-wide hole, and the measured
#: hole is two entries in a vocabulary that already carries seven word-keyed rules. (That count was
#: "ten content rules" for a commit, read off ten example ROWS rather than measured: the rows
#: exercise eight distinct rules, `Wrote N lines` claims three of them, and one of the eight is
#: shape-keyed. Every hand-entered number in this run has been wrong within two passes.)
#:
#: THE TWO REMEDIES ARE NOT THE SAME SIZE, which the old statement hid by making them one problem:
#:   * qwen's is a FIXED VENDOR PHRASE — `Failed to edit, <n> occurrences found for old_string in
#:     <path>. No edits made.`, 43 rows, one template. SIZED 2026-08-06: a rule matching it claims
#:     those 43 and ZERO rows in the other seven corpora, 20,428 rows scanned. Sized is not done,
#:     and the reason is named rather than glossed: the corpus cannot see the case that makes it
#:     dangerous — a model QUOTING the error inside its own answer — because no corpus CLI happens
#:     to do that. That is the `{2,}` bullet bug's exact shape, and it cost real model output once.
#:   * claude's is an OPEN SHELL GRAMMAR. There is no phrase to add: the rule would have to decide
#:     that a line of prose IS a command. Nothing bounds that, and a false positive deletes output.
#:
#: NOT FIXED HERE, deliberately, and it now means two different things. For claude it is the
#: open-ended job it always was. For qwen it is a measured cost with one named unknown, and the
#: unknown is the part no packed corpus can retire.
#:
#: TWO GENUINE INSTANCES OF TEN HITS. An audit swept all eight CLIs blind with a deliberately
#: broad pattern and READ every hit rather than counting: `cwd: /tmp/…` is the chat file's own
#: header in all eight, and hermes' "done — <path>" and opencode's "<path> — run with python
#: snake_zq.py" are the model's own prose naming a file. The raw count would have said eight of
#: eight, which would have been false. Those six are judgements, and they are the auditor's.
STREAM_OWNERSHIP_UNSEEN = {
    ("qwen", "the conversation carries no tool/code ROWS"): {
        "measured": "2026-08-06",
        "configuration": "shipped (blind capture model)",
        "leaked_row": "Failed to edit, 0 occurrences found for old_string in ",
        "why_unseen": "no rule in chain._RULES describes it: the row carries none of the listed "
                      "furniture and none of the listed words. Measured, the SAME sentence under "
                      "a `⎿` gutter IS seen, so this is a missing vocabulary entry and not a "
                      "limit on what the detector can reach",
        "belongs_to": "Phase 4.1's 'tool/code routed OUT but not INTO tool_calls/code_history', "
                      "met from the other side — and it is the answer to what qwen's growing-"
                      "prefix row actually is",
        "and_it_is_not_one_row": "the cited sentence is the RESULT leak. A code axis added 2026-08-07 found five more rows on qwen — `28` `40` `55` `56` `57 curses.wrapper(main)`, the entire assistant turn after 'create a small snake game' — recorded row by row in UNSEEN_SWEEP. This entry names the cli and the check; the sweep enumerates the rows",
    },
    ("claude", "the conversation carries no tool/code ROWS"): {
        "measured": "2026-08-06",
        "configuration": "shipped (blind capture model)",
        "leaked_row": "List1rmhef /tmp/rig-ws-claude-",
        "why_unseen": "no rule describes a bare shell command. Under a `$` prompt or inside a "
                      "`⏺ Bash(…)` call it is seen; the same command uncorrupted and without "
                      "either is not, so the tearing that mangled this text is a second defect "
                      "rather than the cause. Unlike qwen's there is no phrase to add — a rule "
                      "would have to read command SHAPE out of prose",
        "belongs_to": "the same Phase 4.1 item as qwen's, and it is the more serious instance: a "
                      "shell command containing `rm -rf` is recorded as the model's own "
                      "conversational turn, on the CLI that sits on the append-only default store",
        "and_it_is_not_one_row": "the cited row is the COMMAND leak. The same code axis found two more on claude — a bare `13` and a torn `9 import …`, each its own whole assistant turn — recorded in UNSEEN_SWEEP",
    },
}


#: THE EIGHT-CORPUS SWEEP, run 2026-08-07, and the whole point of running it before touching
#: ``chain.is_tool_or_code_row``. This pass MEASURED; it did not fix. The commit that added this
#: record said it "fixed the recorder", which is the card's phrase and the one the next reader will
#: match against — and the recorder is not fixed: it drops 52% of a kimi reply, which is
#: ``BLIND_CAPTURE_TRUNCATION``, found by an audit reading this very claim. Measuring is the card's
#: first step, not its completion. The card's rule for this item is "fix the recorder first"; two
#: entries found by one sweep that judged ten hits is a sample, not a measurement.
#:
#: WHAT WAS SWEPT. Every row that survives into the DURABLE conversation in the shipped (blind)
#: configuration, for all eight CLIs — 924 rows — filtered by a deliberately broad UNANCHORED
#: command/result pattern, and every hit READ in context rather than counted.
#:
#: UNANCHORED ON PURPOSE, and the first version was not. An anchored `^\s*(?:rm|ls|…)` pattern
#: found nothing in claude — because the row that is actually there begins `List1rmhef`, the torn
#: form. An instrument that cannot find the leak already on record is not an instrument, and it
#: reported a clean claude before I noticed.
#:
#: THE RESULT: TEN CANDIDATES, TWO GENUINE, and they are the two already recorded. An independent
#: instrument reproduced an earlier audit's judgement exactly.
#:
#: THE COVERAGE IS BOUNDED TWO WAYS, and the first version of this record claimed neither. It said
#: "the leak set is not a sampling artefact".
#:
#:   BY CAPTURE. The 924 rows are what the SHIPPED BLIND CAPTURE recorded, and that capture takes
#:   one screen: on kimi it drops 52% of a reply and stops mid-sentence
#:   (``BLIND_CAPTURE_TRUNCATION``). A row the capture never wrote cannot become a candidate, so a
#:   sampling stage sits UPSTREAM of this sweep.
#:
#:   BY CATEGORY, which an audit had to find because the sweep had already read these rows and the
#:   PATTERN could not see them. The first pattern matched commands and results only. The card
#:   names three things — history, tool calls AND CODE — and numbered code rows match neither arm.
#:   Adding a code arm took the leak set from two to nine rows on the same two CLIs: qwen's five
#:   (`28` `40` `55` `56` `57 curses.wrapper(main)`, the ENTIRE assistant turn after "create a
#:   small snake game") and claude's two (`13`, and a torn `9 import …`, each its own whole turn).
#:
#: SO "TEN CANDIDATES, TWO LEAKS" WAS A STATEMENT ABOUT ONE AXIS OF ONE SAMPLE. What this record
#: supports now: of the rows the blind capture wrote, along the command, result and code axes,
#: eighteen are candidates and nine are leaks on two CLIs. A fourth axis would be a fourth
#: measurement, and nothing here says there is not one.
#:
#: AND THE DECISIVE FINDING IS IN THE EIGHT THAT ARE NOT LEAKS. FOUR CLIs put a bare shell command
#: on its own row in the durable conversation, as the model's own instruction:
#:     antigravity   'Run the script in your terminal:' / 'python3 snake_zq.py'  / '• Controls: …'
#:     codex         'Run with:'                        / 'python snake_zq.py'   / 'Use arrow keys…'
#:     grok          'Run it:'                          / 'python3 snake_zq.py'  / 'Controls: …'
#:     kimi          the same shape
#: Those rows are indistinguishable BY SHAPE from a shell echo. So the remedy for claude's leak —
#: "teach the detector to read command shape" — would delete the model's run instruction on four of
#: eight CLIs. That was recorded as a risk with no corpus evidence; it now has four instances, and
#: they are pinned below so any future command rule fails here rather than in production.
#:
#: A DISCRIMINATOR THAT DOES NOT WORK, recorded so it is not re-proposed: both genuine leaks carry
#: an ABSOLUTE workspace path (`/tmp/rig-ws-<cli>-…/`) and seven of the eight prose rows use a bare
#: filename. The eighth is opencode's, which is prose AND carries the absolute path — so "absolute
#: path means tool output" deletes it. Seven of nine is not a rule.
#: THE SHIPPED BLIND CAPTURE DROPS HALF OF A REPLY AND NOTHING FAILS. Measured 2026-08-07.
#:
#: The card's own sentence is that our recording is the source of record and must reach 100% ON ITS
#: OWN. On kimi's longest reply it reaches 48%: the blind capture takes one screen, so the durable
#: assistant turn STOPS MID-SENTENCE and the rest of the answer was never written anywhere. All
#: eleven replay checks pass for kimi blind, which is the finding — the suite has no question that
#: asks whether the captured reply is the WHOLE reply.
#:
#: KIMI ONLY, deliberately. hermes, qwen and antigravity all show a longest blind reply shorter
#: than their longest wired one, and that is consistent with the same defect — but a max-over-turns
#: comparison is not guaranteed like-for-like, the wired capture emits 25 turns for kimi's 6
#: (the repaint chain), and a prefix test is defeated by line wrapping and by the pane's scrollbar
#: column appearing inline. I could not establish those three and am not recording them as
#: measured; an audit reached the same boundary independently and drew it in the same place.
#:
#: A BLIND-ONLY SIGNAL WOULD BE WORTH MORE AND DOES NOT WORK — recorded so it is not built. "The
#: reply's last row ends mid-sentence" looks like a truncation detector that needs no wired
#: reference, which is what production would need. Measured across the eight corpora it fires on
#: 35 of claude's 53 replies and 6 of opencode's 7, both of which are byte-identical blind and
#: wired: it is detecting TEARING and prose that ends on a lowercase word, not truncation. It
#: cannot separate the two, so the guard below is a rig comparison and is honest about that.
BLIND_CAPTURE_TRUNCATION = {
    "kimi": {
        "measured": "2026-08-07",
        "blind_chars": 3046,
        "wired_chars": 6345,
        "shared_prefix": 2475,
        "blind_tail": "He counted until his voice gave out, and then he counted in his",
        "wired_tail": "the light no longer needs a keeper, the keeper still needs the light.",
        "why_unseen": "every replay check reads what was captured; none asks whether the capture "
                      "is the whole reply, so a turn that stops mid-sentence is indistinguishable "
                      "from a turn that ended there",
        "belongs_to": "the OPERATOR'S MAIN GOAL, restated 2026-08-07: \"we should have the chain "
                      "method being used so if we don't scroll back we got 100% good data\". The "
                      "blind path must reconstruct the reply by CHAINING successive captures. "
                      "Scrollback is not the route — this entry used to say the wiring was the "
                      "fix and that is superseded",
        "the_data_is_there": "measured by an audit before passing the goal on: kimi's corpus is 59 "
                             "captured screens with no scrollback anywhere, and 117 of 146 "
                             "eight-word phrases from the wired reply are present verbatim in "
                             "those blind screens. The lost text is on blind screens 53-58. The "
                             "recorder had the content and took one screen per turn",
        "and_the_wired_reference_is_dirtier": "most of the 29 phrases that did not match are "
                                              "corrupt on the WIRED side — the ring joins words "
                                              "across the wrap boundary with the space deleted "
                                              "(`thirty ofthem`, `morningat dawn`). Chasing "
                                              "scrollback would import a defect the blind path "
                                              "does not have",
    },
}

#: THE OPERATOR'S MAIN GOAL, MEASURED FOR THE FIRST TIME. 2026-08-07.
#:
#:     "we should have the chain method being used so if we don't scroll back we got 100% good
#:      data. That should be main goal."
#:
#: ``BLIND_CAPTURE_TRUNCATION`` records that kimi's longest reply is 3046 of 6345 chars and stops
#: mid-sentence. What it could not say is whether the blind path COULD have had the rest, because
#: it compared blind against WIRED — and the wired ring is the thing the directive says is not the
#: route. This record answers the question without leaving the blind path at all.
#:
#: THE RECORDER WAS SHOWN THE MISSING TEXT AND KEPT NONE OF IT. Replaying kimi blind, the capture
#: model is handed 62 screens one at a time. The text that never reached the durable history is on
#: seven of them:
#:     'Margaret Anne limped past the reefs'   screens 55-61   not in the durable history
#:     'counted in his head'                   screens 55-61   not in the durable history
#:     'the light no longer needs a keeper'    screens 60-61   not in the durable history
#: No scrollback is involved anywhere in that measurement. The recorder takes ONE screen per turn
#: and does not chain them, so a reply that outgrows a screen loses its tail — and the tail was on
#: the next six screens the recorder read and discarded.
#:
#: THE MAGNITUDE, on the same instrument: of the 950 eight-word phrases on screens 55-61, 473 are
#: absent from the durable history. That number is an UPPER BOUND on what chaining would recover,
#: not an estimate of it — a screen also carries the CLI's own furniture, and no part of this
#: measurement separates the two. It is here so the record has a size rather than an anecdote.
#:
#: AND THERE IS A SECOND REASON IT MUST STAY HEDGED, which an audit established by reporting an
#: IMPOSSIBLE result rather than a number. Scoring recovery against the WIRED reply in
#: non-overlapping phrases gave: durable history 561/679, a merge 481/679, and the crude
#: concatenation ALSO 481/679. A concatenation cannot score the same as a merge of itself, and
#: neither can score BELOW the history derived from those same screens. The reference is
#: confounded — it comes from the wired ring, which wraps differently and joins words across the
#: wrap with the space deleted, so the two sides tokenise differently.
#: THE CONSEQUENCE IS GENERAL: neither side currently has a sound way to say how much of a reply
#: a path holds. A per-reply completeness NUMBER needs a reference that is not the wired ring.
#: Until there is one, 'the phrases are present and appear exactly once' is the strongest claim
#: available, and it is the one the test below makes.
#:
#: WHAT FAILS AND WHEN. The test below fails if the phrases stop appearing on the screens (the
#: corpus changed — re-measure) and if they START appearing in the durable history (chaining
#: landed — retire this entry and move the criterion to closed). Until now nothing in the suite
#: measured per-reply completeness at all, which is how the truncation survived seventy-nine
#: passes behind a green gate.
BLIND_CHAIN_RECOVERABLE = {
    "kimi": {
        "measured": "2026-08-07",
        "screens_shown": 62,
        "phrases": (("Margaret Anne limped past the reefs", 7),
                    ("counted in his head", 7),
                    ("the light no longer needs a keeper", 2)),
        "window": (55, 62),
        "phrases_on_those_screens": 950,
        "absent_from_the_durable_history": 473,
        # WHAT THE MERGE HAS TO DO. Prototyped 2026-08-07, NOT wired in, retracted once and
        # UN-RETRACTED after the retraction turned out to be the mistake. Every figure below is
        # re-derived here, including the ones that came from an audit.
        #
        # THE SHAPE. The pane REDRAWS rather than scrolls — screen 55 ends with the CLI's status
        # box and screen 56 opens mid-sentence, only 6 of 43 rows equal at the same index — so a
        # merge on ROW LISTS joins 1 of 61 pairs. It also RE-WRAPS, so row equality is the wrong
        # test. And a VERIFIED exact overlap (largest k where the accumulator ends with the new
        # screen's first k chars) joins 2 of 59: the accumulator's tail is the previous screen's
        # chrome and it does not recur at the next screen's head. Exact matching cannot carry this,
        # which is why every working variant probes.
        #
        # THE DISCRIMINATOR IS `find` vs `rfind`, not the probe length. Splice `acc[:i] + s` where
        # `i` locates the new screen's head in the accumulator:
        #   probe          30      40      60      80     120     200
        #   find         6394    6841    6841    6841    7315    7315
        #   rfind       31320   29093   28713   28333   25311   10213
        # (A third form — `acc + s[len(acc)-i:]` — is neither, and is what produced an earlier
        # 32,757: it appends nothing when the new screen is shorter than the overlap, so it drops
        # text and splices mid-phrase. That was my bug, not a property of the strategy.)
        #
        # AND RECOVERY REALLY DOES TRADE AGAINST DE-DUPLICATION. Graded on DISTINCT 8-word phrases
        # recovered against phrases REPEATED — both computed from the blind screens alone, which is
        # the point of the metric, since pass 88 established the wired ring cannot be a reference:
        #   crude concatenation   110,066 chars   2,434 distinct   1,567 repeated  (64%)
        #   rfind, probe 60        28,713          1,614             295           (18%)
        #   rfind, probe 200       10,213          1,278              53            (4%)
        #   find,  probe 60         6,841          1,210               0            (0%)
        # `find` reaches zero duplication by RECOVERING LEAST. 404 eight-word phrases present under
        # rfind are absent under find, and a material share of them is the numbered code preview —
        # `") 17 stdscr.addch(food[0], food[1], '*') 18 for y,` — the exact material the code axis
        # was added to this card to protect. (An audit put that share at half; my own classifier
        # says 106 of 404, 26%. The share is disputed; the 404 is not.)
        #
        # SO A MERGE MUST SATISFY BOTH, NOT TRADE THEM, and the three recorded phrases are NOT a
        # quality metric — every variant above passes that bar, including the crude concatenation
        # at 64% duplication. It is the right assertion for the TEST because it is stable and
        # cheap; it cannot rank merges, and a record that used it to rank them was withdrawn.
        #
        # THE "OVERLAP MERGE" ITSELF — named since pass 87, never built until an audit built it,
        # and it DEGENERATES TO THE CONCATENATION. Longest suffix of the accumulator that is a
        # prefix of the new screen, append the remainder; order preserved, nothing deleted:
        #     proper overlap, word boundary   cover 2419, repeat 1551, alien   0
        #     proper overlap, char boundary   cover 2095, repeat 1540, alien 350
        #     crude concatenation             cover 2434, repeat 1567, alien   0
        # The word-boundary version is the concatenation to within fifteen windows and sixteen
        # repeats. That is the redraw diagnosis confirmed at word granularity: the seam the whole
        # idea assumes — a suffix of one screen being a prefix of the next — DOES NOT EXIST in this
        # data, which is why the naive row merge joined 1 of 61 pairs. The char-boundary version is
        # worse and shows why: splitting mid-word invents 350 windows. (An audit measured
        # 2419/1551 and 2427/1567 for its two variants; mine are above. The CONCLUSION is identical
        # on both instruments and neither of us should quote the other's cell.)
        #
        # FOUR MORE SPLICE FAMILIES TRIED 2026-08-07, NONE BEATS THE FRONTIER, recorded so they are
        # not re-tried: requiring the overlap to VERIFY completely collapses to the concatenation
        # (105,496 / 2,419 / 1,551) because a complete overlap almost never exists — the same
        # reason the exact-suffix merge joins 2 of 59. Accepting the longest PARTIAL agreement at
        # 0.6 / 0.8 / 0.95 gives (20,488 / 1,523 / 1,022), (50,742 / 2,024 / 1,442) and
        # (101,434 / 2,375 / 1,538) — all worse on duplication than rfind at probe 60. The best
        # measured point remains rfind at probe 200.
        #
        # AND THE METRIC ONLY JUDGES WHAT IT MEASURES. The four variants are built in the test, so
        # until a merge exists in `chain` this ranks PROTOTYPES; an audit caught the test claiming
        # otherwise. `_PRODUCT_MERGE_NAME` closes that: a candidate is graded on the same triple
        # and must sit strictly inside the frontier, and one landing under any other name fails.
        "merge_shape": {"row_list_pairs_joined": (1, 61),
                        "verified_exact_overlap_pairs_joined": (2, 59),
                        "input_chars": 110066,
                        # (chars, distinct 8-word phrases, phrases repeated)
                        "crude_concatenation": (110066, 2434, 1567),
                        "rfind_probe_60": (28713, 1614, 295),
                        "rfind_probe_200": (10213, 1278, 53),
                        "find_probe_60": (6841, 1210, 0),
                        "phrases_only_under_rfind": 404},
    },
}

#: FAITHFUL, MEASURED PER CLI FOR THE FIRST TIME — 2026-08-07, shipped blind configuration, every
#: check green. The criterion is "turn structure exact per CLI"; the six-step protocol sends six
#: prompts, so six assistant turns is the target. Three CLIs, three different failure modes:
#:
#:   kimi   6 user / 6 assistant   structure RIGHT, content cut — the tail of the longest reply is
#:                                 lost (BLIND_CAPTURE_TRUNCATION, and its text was on seven
#:                                 screens the recorder read).
#:   grok   6 user / 5 assistant   A WHOLE REPLY IS MISSING. And the story reply is truncated at
#:                                 the HEAD, opening mid-sentence on 'knew by heart and signed the
#:                                 book with a hand that did not shake' — the OPPOSITE end from
#:                                 kimi's, which no record covered.
#:   claude 6 user / 53 assistant  EIGHT-FOLD INFLATION, with pane furniture and two different
#:                                 outputs inside single turns: 'Hi ag1i#!/usr/bin/env python3ou?'
#:                                 is a greeting spliced with a shebang.
#:
#: FOUND BY AN AUDIT WHILE MAPPING THE CLIs, not by anything in this suite — which is the finding
#: as much as the numbers are. BLIND_CAPTURE_TRUNCATION covers kimi only, and FAITHFUL has been
#: listed as open-but-unmeasured for the whole card. This is what it looks like measured.
#:
#: NOT FIXED HERE. Head truncation and turn inflation are recorder defects on the same seam as the
#: tail loss, and the operator's order is binding: the blind path reaches 100% by CHAINING, and
#: for claude/qwen/grok the vendor JSONL is now the primary source. These are recorded so the work
#: is sized against something measured rather than against "FAITHFUL is open".
BLIND_HISTORY_FIDELITY = {
    "kimi": {"user": 6, "assistant": 6, "defect": "tail of the longest reply lost"},
    "grok": {"user": 6, "assistant": 5,
             "defect": "one reply missing entirely; the story reply truncated at the HEAD",
             "head_opens": "knew by heart and signed the book with a hand that did not shake"},
    "claude": {"user": 6, "assistant": 53,
               "defect": "8x turn inflation, pane furniture and spliced outputs inside turns",
               "spliced": "#!/usr/bin/env python3"},
}

UNSEEN_SWEEP_PATTERN = re.compile(
    r"\b(?:rm|ls|cat|cd|mkdir|chmod|cp|mv|touch|grep|find|sed|awk|git|python3?|pip3?"
    r"|npm|node|pytest|curl|wget|tar)\s+(?:-\S+\s+)*\S*[/.]\S*"
    r"|(?i:failed to edit|error:|no such file|traceback|permission denied"
    r"|command not found|occurrences found|exit code \d)"
    # --- THE CODE AXIS, and the first version of this sweep did not have it -------------------
    # The pattern above matches COMMANDS and RESULTS. The card names three things — history, tool
    # calls AND CODE — and code rows match neither arm: run the command/result pattern against
    # `28` or `57 curses.wrapper(main)` and it returns False on every one. So "ten candidates, two
    # leaks" was bounded by CATEGORY as well as by capture, and an audit found a code leak by
    # looking down the axis this sweep had not swept.
    #
    # Adding it found leaks on TWO CLIs, not one: qwen's five rows and claude's two.
    r"|^\s*\d{1,4}\s*$|^\s*\d{1,4}\s+\S"
    r"|\b(?:def |class |import |from \w+ import |return |elif |lambda )")

#: cli -> ((citation, verdict), …). ``leak`` rows are tool material in the conversation and must
#: appear in ``STREAM_OWNERSHIP_UNSEEN``; ``prose`` rows are the model's own words and must stay.
UNSEEN_SWEEP = {
    "antigravity": (("python3 snake_zq.py", "prose"),),
    "claude": (("List1rmhef /tmp/rig-ws-claude-", "leak"),
               ("Run it with python3 snake_zq.py. Arrow keys steer", "prose"),
               # CODE, and each is an entire assistant turn: a bare line number and a torn
               # numbered source row. Both found only once the code axis was swept.
               ("13", "leak"),
               ("9 import rnodolaylTrue)e. Arrow keys to move", "leak")),
    "codex": (("python snake_zq.py", "prose"),),
    "grok": (("python3 snake_zq.py", "prose"),),
    "hermes": (("pygame snake, ~50 lines: arrow keys to steer", "prose"),),
    "kimi": (("python3 snake_zq.py", "prose"),),
    "opencode": (("— run with python snake_zq.py. Arrow keys or WASD.", "prose"),
                 # surfaced by the code arm's `return ` — "he would return smelling of soot".
                 ("he would return smelling of soot and brine", "prose")),
    "qwen": (("Done — snake_zq.py (~50 lines, stdlib curses)", "prose"),
             ("Failed to edit, 0 occurrences found for old_string in ", "leak")),
    # qwen's five code rows — `28` `40` `55` `56` `57 curses.wrapper(main)`, the whole assistant
    # turn — WERE HERE and are FIXED as of 2026-08-07 by chain._is_numbered_source_turn. They are
    # gone from this record because the record's rule is that a citation which is no longer in the
    # durable conversation must be retired; `test_the_numbered_source_turn_rule_took_qwens_leak`
    # is what holds the fix down.
}

#: WHY THE DETECTOR MISSES THE NUMBERED ROWS, and what it would cost to fix. The corpus row is
#: `    57 curses.wrapper(main)` — ONE space after the line number — and chain's `numbered file
#: listing` rule is ``_EDGE \s*\d{1,4}\s{2,}\S``, which needs TWO. It misses by one space, on the
#: rule that exists for exactly this shape.
#:
#: SIZED 2026-08-07, AND A SPACE COUNT IS NOT THE FIX. Relaxing `\s{2,}` to `\s+` newly claims 218
#: rows across the eight corpora, and they are not all code: grok's workspace picker
#: (`┃  1 (○) rig-ws-grok-… (current)  /tmp/rig-ws-grok-…`, 7 rows), hermes' status banner
#: (`29 tools · 74 skills · /help for commands`, 36) and opencode's `0 tokens` are NUMBERED UI.
#: Routing them out of the conversation is defensible — they are not the model's words — but the
#: rule would own them as CODE, which is the wrong owner and the card's "at most one owner" is
#: about exactly that.
#:
#: AND IT WOULD STILL MISS MOST OF THE LEAK. Four of qwen's five rows and one of claude's two are
#: BARE LINE NUMBERS with no source text at all — the capture cut the row after the number — and no
#: space count claims those. A rule that did would claim any row that is just a number.
#: RE-DERIVED BY ``test_the_row_level_widening_is_re_derived_not_read``, not typed. The first
#: version of this record was a hand-entered 218 that NO test read, and an audit could not
#: reproduce it — measuring the same relaxation four ways and getting 637, 230, 38 and 2. Both of
#: us were right about different things: 218 is the rows that go ASSISTANT -> CODE, and 230 is that
#: plus 12 codex rows like `└ 58 snake_zq.py` that go TOOL -> UNKNOWN because a second owner starts
#: claiming them. The fuller number is the one that describes what the change does, so both are
#: here and both are derived. This is the class the run has closed before — SCROLLBACK_WIRING_COST
#: was made suite-derived after its hand-entered numbers were wrong twice in three days — and I
#: pinned a hand-count in the same commit that left this one unpinned.
#: WHAT THE 1-BASED DISCRIMINATOR COSTS, recorded because it is a real loss and not a free win.
#: ``chain._is_one_based_run`` rejects a turn whose line numbers are 1, 2, 3, … — a model's list
#: rather than a file's lines. A preview of a file's FIRST lines is numbered exactly that way and
#: is no longer claimed, and rows numbered `1` are not hypothetical: they occur on three CLIs.
#: The trade is this module's usual one — a leak is visible and recoverable, a deleted answer is
#: neither — and it took one arm with it: `#!` can only ever sit on line 1, so the shebang arm
#: became unreachable and ``test_every_numbered_source_arm_is_load_bearing`` is what said so.
ONE_BASED_DISCRIMINATOR_COST = {
    "measured": "2026-08-07",
    "gives_up": "a preview of a file's first lines, numbered 1, 2, 3",
    # MY measurement, not the one filed with the finding. An audit cited claude 7 / kimi 49 /
    # qwen 7; walking every corpus row for `^\s*1(?:\s|$)` I get qwen 13 and an opencode 1 as
    # well. Different instruments, and I am not shipping a number I did not derive — this one is
    # re-derived by test_the_row_level_widening_is_re_derived_not_read.
    "rows_numbered_one_in_corpora": {"claude": 7, "opencode": 1, "kimi": 49, "qwen": 13},
    "arm_it_made_dead": "shebang",
}

ONE_SPACE_WIDENING = {
    "measured": "2026-08-07",
    "assistant_to_code": 218,
    "owner_changes_total": 230,
    "numbered_ui": ("grok", "hermes", "opencode"),
    "bare_number_rows_still_missed": 5,
}

#: The four bare-command rows, verbatim. A rule that claims these deletes a model's instruction.
BARE_COMMAND_PROSE = ("python3 snake_zq.py", "python snake_zq.py")


#: (cli, check) -> the row count that USED to leak, closed 2026-08-04 by the chain-integrity stage
#: (``chat_history/chain.py``, card section 4 / acceptance item 3).
#:
#: THE HISTORY IS THE POINT. The stream-ownership canary was rewritten after an audit proved the
#: shipped one could not see qwen's tool rows; the truth was worse than the finding, because the
#: old detector was anchored at line start and fired ZERO times on all eight CLIs, so this
#: non-waivable check had passed vacuously for the whole life of the corpus. With a detector that
#: works, three CLIs leaked — and what leaked was CODE, the created file's own body, sitting in
#: the conversation instead of code_history. It was recorded rather than fixed at the time because
#: the fix is a seam every CLI's assistant lane runs through and needed its own measurement pass.
#: This is that pass.
#:
#: PINNED IN BOTH DIRECTIONS by ``test_stream_ownership_is_closed_and_the_router_is_what_closed_it``:
#: each check must PASS now, and with the router disabled each must return to EXACTLY the count
#: below. A fix that cannot produce its own defect on demand is a fix nobody can grade.
#:
#: AND "CLOSED" MEANS THESE ROWS, NOT THIS CLI. qwen appears here with 34 row-shaped leaks closed
#: and appears in ``STREAM_OWNERSHIP_UNSEEN`` above with a sentence-shaped one still live in the
#: shipped configuration. Reading this map as "qwen's ownership is done" is what an audit had to
#: correct; the counts are exact and the scope is exactly the rows the detector can see.
STREAM_OWNERSHIP_CLOSED = {
    ("qwen", "the conversation carries no tool/code ROWS"): 34,
    ("hermes", "the conversation carries no tool/code ROWS"): 30,
    ("claude", "the conversation carries no tool/code ROWS"): 7,
}

#: What each of the three WAS leaking, kept because the next regression will look like one of
#: these. Reproduce any of them with `scripts/cli_shape_rig.py replay --cli <name>` after making
#: `chain.route_output` a passthrough.
STREAM_OWNERSHIP_CLOSED_NOTES = {
    #: THE QWEN BASELINE IS NOT LIKE-FOR-LIKE, measured 2026-08-06 during the confined
    #: re-collection and recorded here BEFORE anyone re-pins against it. The shipped qwen corpus
    #: records a STUCK MODEL: qwen sent an Edit whose `old_string` did not match, was told "Failed
    #: to edit, 0 occurrences found", and retried — 84 failed-edit rows and 41 rejected-call rows
    #: for one edit that never landed. The confined re-collection has ZERO of either; that edit
    #: succeeded. Per-rule, the tool count falls 108 -> 12 almost entirely through
    #: `qwen rejected call` (41 -> 0) and `glyph + shell cmd` (57 -> 6), while the OTHER qwen
    #: shapes still match — so it is not a rendering change, and rows/screen 38.4 -> 25.5 is far
    #: too small to be capture timing. The recorded RUN behaved differently, and the old recording
    #: is the broken one.
    #:
    #: CONSEQUENCE FOR THE RE-PIN: qwen's numbers here — and the production-scrollback counts
    #: (qwen 66, kimi 12) from the same corpus — must be RE-DERIVED, not compared. The honest
    #: statement is not "34 became N" but "the old number was measured on a run where the model
    #: could not complete its edit; here is the new one, measured on a run where it could."
    #:
    #: AND TWO CONSTRAINTS ON HOW THAT RE-DERIVATION CAN BE DONE, both measured 2026-08-06 and
    #: recorded here because each of them silently produces a number that looks like an answer:
    #:   1. NOT BY COUNTING THE RING WITH TODAY'S DETECTOR. An audit tried and stopped: the ring
    #:      is the STRIP render, the detector's rules anchor on `_EDGE` — rendered pane furniture
    #:      — so the two are different renderings of the same session. It shows as claude 161
    #:      screen tool rows against 82 ring, hermes 538 against 47, on MORE total rows. That is
    #:      a rendering difference reported as a leak measurement.
    #:   2. NOT FROM opencode's RING AT ALL. Its capture carries no newlines — 342,727 bytes over
    #:      six files, longest line 163,969 at 122 columns — so there are no rows to count. The
    #:      rig now measures and records this per run (`ring_structured` / `ring_note`); read it
    #:      before reading the ring.
    "qwen": "34 rows, all CODE LISTING rows from the write/read previews — '22         "
            "stdscr.border()' etc. qwen also folds consecutive screen rows into one paragraph, "
            "which glues the pane's right-edge scrollbar column (U+2588/U+2502) onto the front "
            "of the next row; that fold is why the old ^-anchored detector could not see them.",
    "hermes": "30 rows, the created file's unnumbered '+' diff body — '+    direction = (1, 0)'. "
              "hermes is the only CLI in the corpus that emits bare +/- file rows.",
    "claude": "7 rows: code-listing rows plus repaint-torn tool rows ('Ran 1 shell command "
              ".do'forryou?zation'). claude's body carries character-level tearing, so part of "
              "its leak is a classify() 'polluted'/'tear' problem rather than a row-shape one — "
              "the router takes both out of the conversation, but a torn row is only ROUTED, not "
              "understood, and reconstructing it is still open.",
}


def test_the_closed_stream_ownership_records_are_still_present():
    """THE ANTI-DELETION GUARD for the CLOSED record, and it is the same hole that moved qwen's
    live-only record out of a prose paragraph: an EMPTY mapping satisfies every "for each entry…"
    loop vacuously. Measured — `STREAM_OWNERSHIP_CLOSED = {}` leaves all 41 tests in this file
    green, so the entire both-directions proof that the router is what closed the leak can be
    deleted without a single failure.

    This is the sibling of ``test_the_known_live_only_records_are_still_present``. That guard was
    added after an audit deleted a record and watched the suite stay green; the identical hole was
    left open in the structure next to it, which is the usual way a lesson fails to generalise.
    """
    for cli in ("qwen", "hermes", "claude"):
        key = (cli, "the conversation carries no tool/code ROWS")
        assert key in STREAM_OWNERSHIP_CLOSED, (
            f"{cli}'s closed stream-ownership record is gone. The record is what proves the ROUTER "
            f"closed the leak — with the router disabled the leak must return at exactly the "
            f"recorded count. Deleting the entry deletes the proof, not the defect.")
        assert cli in STREAM_OWNERSHIP_CLOSED_NOTES, f"{cli}: closed with no note saying what it was"


def test_the_cadence_sampling_actually_samples_something():
    """``_PHASES = ()`` leaves every CLI's grading loop empty and all 41 tests in this file green —
    measured. The offsets ARE the exhaustive pass, so an empty tuple turns the whole corpus replay
    off, silently, in one character.

    A floor rather than an equality: widening the sampling is a decision somebody may legitimately
    make, emptying it is not.
    """
    assert len(_PHASES) >= 1 and 0 in _PHASES, (
        f"_PHASES is {_PHASES!r} — the exhaustive replay grades nothing. Phase 0 is the pass every "
        f"recorded count in this file was measured at.")
    assert len(PRODUCTION_PHASES) == PRODUCTION_EVERY, (
        f"production cadence samples {len(PRODUCTION_PHASES)} of every {PRODUCTION_EVERY} frames, "
        f"so some offset is never replayed — that is a gap in coverage, not a smaller run")


def test_stream_ownership_is_closed_and_the_router_is_what_closed_it(rig, capsys, monkeypatch):
    """The closed record, pinned in BOTH directions — the shape the open record had.

    Half a proof would be "the check passes now", which any accident satisfies: a parser that
    stopped emitting those rows, a corpus that lost them, a check that broke. So the second half
    disables ``chain.route_output`` and requires the leak to come back at EXACTLY the recorded
    count. If the fix cannot reproduce the defect on demand, it is not known to be the fix.
    """
    import chat_history.chain as chain
    import chat_history.store as store
    for (cli, check), was in sorted(STREAM_OWNERSHIP_CLOSED.items()):
        ok, line = _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)[check]
        assert ok, (
            f"{cli}: '{check}' is failing again — {line}. The leak came back; fix it or move the "
            f"entry to STREAM_OWNERSHIP_OPEN with a fresh measurement.")
        assert cli in STREAM_OWNERSHIP_CLOSED_NOTES, f"{cli}: closed with no note saying what it was"

        passthrough = lambda text: chain.Routed(conversation=str(text or ""), spans=(), counts={})
        monkeypatch.setattr(chain, "route_output", passthrough)
        monkeypatch.setattr(store.chain, "route_output", passthrough)
        off_ok, off_line = _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)[check]
        monkeypatch.undo()
        assert not off_ok, (
            f"{cli}: with the chain-integrity router disabled the corpus is STILL clean, so the "
            f"router is not what closed this — find out what did before trusting the record")
        found = int(off_line.split("— ")[1].split(" row(s)")[0])
        assert found == was, (
            f"{cli}: router-off leak is {found} rows, recorded {was}. The defect the fix removes "
            f"is no longer the defect that was measured — re-measure both and say which moved.")


def test_the_known_live_only_records_are_still_present():
    """THE ANTI-DELETION GUARD, and every loop-based test above needs it to mean anything.

    A mapping that is EMPTY satisfies every "for each entry …" assertion vacuously, so without
    this the whole structure could be deleted and the suite would stay green — which is the exact
    failure that moved qwen's record out of a prose paragraph in the first place. Removing a
    record is a decision, and it should require deleting a line here that says why it was kept.

    A defect leaves this list by being FIXED (re-measure live and say so) or by becoming
    detectable offline (move it to PRODUCTION_CADENCE_OPEN, where the staleness rules take over).
    Neither of those is "the dict got smaller".
    """
    assert ("qwen", "no growing-prefix assistant duplicates") in LIVE_ONLY_OPEN, (
        "qwen's live-only growing-prefix record is gone. It was measured on four live runs by two "
        "people and no offline gate can see it yet — if it has been fixed, say so with a live "
        "measurement; if it became detectable offline, it belongs in PRODUCTION_CADENCE_OPEN.")


def _rig_code_and_prose(path=None) -> tuple:
    """``(code_only, prose_only)`` for the rig's source — comments and docstrings separated out.

    WHY THE SPLIT EXISTS. The blocker predicates are ``substring in src`` over raw source text,
    and an audit measured the failure that allows: delete the implementing lines but keep the old
    form QUOTED IN A COMMENT, and both predicates still report holding. The implementation is gone
    and the blocker says it is there.

    That is not a generic worry about substring matching — it is THIS codebase's habit. Replacing
    code while keeping the old form verbatim in a comment as the record of what was fixed has
    happened four times in this run alone (the ``{2,}`` bullet bound, "exactly three --bind", the
    argv[0] wrapper, the trust dialog). So the single most likely way these lines ever change is
    precisely the input that silently keeps the blocker green — and the trigger it disarms is
    "wire the scrollback, the predicate stops holding, re-measure", with the scrollback wiring
    still on the not-done list.

    Docstrings are separated too, not only ``#`` comments: a long block comment and a module
    docstring are the same habit in this file, and a needle preserved in either is prose. A STRING
    token is treated as prose when it stands alone as its own statement, which is what a docstring
    is; a string used as a VALUE stays in the code, because the needles themselves contain string
    literals (``asst[i - 1]["text"]``) and blanking those would make every predicate unmatchable.
    """
    import io
    import tokenize as _tok

    src = (Path(path) if path else _RIG).read_text(encoding="utf-8")
    code_lines = src.splitlines()
    prose: list = []
    #: token types after which a bare STRING is a docstring rather than a value
    starts = {_tok.NEWLINE, _tok.NL, _tok.INDENT, _tok.DEDENT, _tok.ENCODING}
    prev = _tok.ENCODING
    try:
        for tok in _tok.generate_tokens(io.StringIO(src).readline):
            is_prose = tok.type == _tok.COMMENT or (tok.type == _tok.STRING and prev in starts)
            if is_prose:
                prose.append(tok.string)
                (srow, scol), (erow, ecol) = tok.start, tok.end
                for row in range(srow, erow + 1):
                    line = code_lines[row - 1]
                    a = scol if row == srow else 0
                    b = ecol if row == erow else len(line)
                    code_lines[row - 1] = line[:a] + " " * (b - a) + line[b:]
            if tok.type not in (_tok.COMMENT, _tok.NL):
                prev = tok.type
    except (_tok.TokenError, IndentationError):          # unparsable: fail closed, prose empty
        return src, ""
    return "\n".join(code_lines), "\n".join(prose)


def test_a_blocker_cannot_keep_holding_on_a_comment_alone():
    """THE MUTATION, executed: delete the implementation, keep the old form as a note.

    Measured before the fix — both predicates still reported holding, so a live-only record's
    trigger would stay disarmed with the thing it describes removed. The split makes "we kept it
    as a note" and "it is still implemented" different observations, which is the same correction
    this run has made to a record five times now.
    """
    code, prose = _rig_code_and_prose()
    assert code.strip() and len(code) > 0.5 * len(_RIG.read_text(encoding="utf-8")), (
        "the code/prose split threw most of the file away — a predicate run against that would "
        "report NOT holding for everything, which is a false alarm rather than a false green")
    raw = _RIG.read_text(encoding="utf-8")
    for name, (meaning, holds) in sorted(LIVE_ONLY_BLOCKERS.items()):
        assert holds(code), f"{name}: does not hold against code-only source — see the test below"
        # THE MUTATION AS A REAL FILE, run through the real split. An earlier version of this test
        # appended the comment to the ALREADY-SPLIT code and then asked the predicate about that
        # string — so it matched the test's own appendix and reported the split had failed. The
        # simulation has to enter the pipeline where the source does.
        mutated = raw
        for needle in _BLOCKER_NEEDLES[name]:
            mutated = mutated.replace(needle, "REMOVED_BY_THIS_TEST")
        mutated += "\n# was: " + " ".join(_BLOCKER_NEEDLES[name]) + "  (kept as the record)\n"
        scratch = Path(tempfile.mkdtemp()) / "mutated_rig.py"
        try:
            scratch.write_text(mutated, encoding="utf-8")
            mutated_code, mutated_prose = _rig_code_and_prose(scratch)
            for needle in _BLOCKER_NEEDLES[name]:
                assert needle in mutated_prose, "the simulated note did not land in the prose half"
            assert not holds(mutated_code), (
                f"{name} still holds with its implementation replaced and the old form kept only "
                f"in a comment. A blocker that cannot stop holding disarms the re-measure trigger "
                f"this whole structure exists for.")
        finally:
            shutil.rmtree(scratch.parent, ignore_errors=True)


#: The exact fragments each predicate looks for. Redundant with the lambdas ON PURPOSE, the way
#: LIVE_ONLY_EXPECTED_BLOCKERS is redundant with the entries: the test above has to be able to
#: REMOVE what a predicate matches in order to prove the predicate can go False.
_BLOCKER_NEEDLES = {
    "rig_capture_stub_is_scrollback_blind": (
        "m.holo.capture = lambda addr, **kw: _capture_model(cur, **kw)", "def _capture_model"),
}


def test_every_blocker_needle_is_absent_from_the_rigs_prose():
    """The other half, and it is the half that makes the split honest: if a needle appears in a
    comment TODAY, then tomorrow's deletion of the code leaves the comment behind and nothing can
    tell the difference. Measured today: 3 occurrences in code, 0 in prose."""
    code, prose = _rig_code_and_prose()
    for name, needles in sorted(_BLOCKER_NEEDLES.items()):
        for needle in needles:
            assert needle in code, f"{name}: {needle!r} is not in the rig's CODE any more"
            assert needle not in prose, (
                f"{name}: {needle!r} appears in a comment or docstring in the rig. Rephrase the "
                f"note — while the fragment is quoted in prose, deleting the implementation "
                f"cannot make this blocker go False.")


def test_live_only_blockers_still_hold():
    """A LIVE-ONLY record is guarded by its BLOCKERS, because nothing else can guard it.

    The defect itself is invisible to every offline gate — that is what "live only" means — so
    the thing this asserts is the set of harness limitations that make it invisible. When one of
    them is removed, the record must be re-examined rather than left describing a world that has
    moved on. The failure message says exactly what to do.
    """
    # CODE ONLY — a predicate that matches a comment reports the implementation is still there
    # when it has been deleted. See _rig_code_and_prose.
    src, _prose = _rig_code_and_prose()
    for (cli, check), entry in sorted(LIVE_ONLY_OPEN.items()):
        for name in entry["blocked_offline_by"]:
            meaning, holds = LIVE_ONLY_BLOCKERS[name]
            assert holds(src), (
                f"{cli}/{check}: the blocker {name!r} NO LONGER HOLDS — {meaning}.\n"
                f"The offline harness may now be able to see this defect. Re-measure it "
                f"(see the entry's `repro`), and if it now fails offline move the entry into "
                f"PRODUCTION_CADENCE_OPEN where the staleness rules apply. If it still cannot "
                f"be seen offline, replace this blocker with the reason that is true now.")


def test_every_live_only_entry_is_well_formed():
    """A record that is missing its measurement or its repro is a memory. Executed, because the
    version of this record that lived as prose inside another entry's string was deletable
    without a single test noticing."""
    for key, entry in sorted(LIVE_ONLY_OPEN.items()):
        assert isinstance(key, tuple) and len(key) == 2, key
        cli, check = key
        assert cli in _corpora(), f"{cli}: live-only record for a CLI with no corpus"
        assert check in REQUIRED, (
            f"{check}: a live-only record is only worth keeping for a NON-WAIVABLE check — "
            f"anything else belongs in KNOWN_LIMITS with its reason")
        for field in ("measured", "repro", "blocked_offline_by"):
            assert entry.get(field), f"{key}: live-only record is missing {field!r}"
        assert len(entry["measured"]) > 200, (
            f"{key}: 'measured' must carry the numbers and how they were obtained, not a label")
        for name in entry["blocked_offline_by"]:
            assert name in LIVE_ONLY_BLOCKERS, (
                f"{key}: blocker {name!r} has no predicate, so nothing checks it — the whole "
                f"point of this structure is that the blockers are asserted")


def test_every_live_only_entry_carries_exact_structured_numbers():
    """THE MEASUREMENT MUST BE DATA, not a paragraph that happens to contain digits.

    The audit finding this answers: every number lived in the ``measured`` prose and the only
    thing asserted about it was that the string was longer than 200 characters, so "pairs = 2"
    could be edited to 999 and the suite stayed green. Fields are typed, bounded and mutually
    consistent here, so a number that moves has to move somewhere a test is looking.
    """
    for key, entry in sorted(LIVE_ONLY_OPEN.items()):
        assert entry["status"] in _LIVE_ONLY_STATUS, (
            f"{key}: status {entry['status']!r} — a record that is not open is not a record, it "
            f"is a changelog entry; delete it and say so in the log")
        assert entry["cause_status"] in _LIVE_ONLY_CAUSE_STATUS, key
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry["observed"]), (
            f"{key}: 'observed' must be an absolute date — a measurement without one cannot be "
            f"called stale by anybody")
        assert entry["runs"] >= 1 and entry["observers"] >= 1, key
        assert len(entry["chats"]) == entry["runs"], (
            f"{key}: {entry['runs']} runs but {len(entry['chats'])} chat ids — the ids ARE the "
            f"evidence, and a count without them is the prose version wearing a field name")
        for chat in entry["chats"]:
            assert re.fullmatch(r"chat_\d{8}_\d{6}_[0-9a-f]{8}", chat), f"{key}: {chat!r}"
        assert len(set(entry["chats"])) == len(entry["chats"]), f"{key}: a chat id is repeated"
        lo, hi = entry["all_pairs_range"]
        assert 0 < lo <= hi, f"{key}: all_pairs_range {(lo, hi)} is not a range"
        nlo, nhi = entry["non_adjacent_range"]
        assert 0 <= nlo <= nhi, key
        # THE IDENTITY, not an inequality. All-pairs IS adjacent plus non-adjacent, on every
        # single run — and because this entry states the adjacent count as CONSTANT across every
        # run, the all-pairs range is fully determined by the non-adjacent range. The first
        # version of this check was a pair of inequalities, and an audit walked straight through
        # it: changing non_adjacent_range from (0, 2) to (1, 2) satisfied both while the prose
        # still said 0 to 2. A consistency guard that admits contradictory data is decoration.
        assert (lo, hi) == (entry["adjacent_pairs"] + nlo, entry["adjacent_pairs"] + nhi), (
            f"{key}: all-pairs is recorded as {lo}..{hi}, but adjacent={entry['adjacent_pairs']} "
            f"on every run and non-adjacent={nlo}..{nhi} makes it "
            f"{entry['adjacent_pairs'] + nlo}..{entry['adjacent_pairs'] + nhi}. Two of these "
            f"three numbers were measured and one was edited — re-measure, do not reconcile.")


def test_the_prose_measurement_agrees_with_its_own_structured_numbers():
    """Both halves are kept because they do different jobs — the fields are checkable, the prose
    says how they were obtained — and a record whose two halves disagree is worse than either on
    its own. So the prose has to contain the numbers the fields declare."""
    for key, entry in sorted(LIVE_ONLY_OPEN.items()):
        prose = entry["measured"]
        lo, hi = entry["all_pairs_range"]
        nlo, nhi = entry["non_adjacent_range"]
        # EVERY bound, including the non-adjacent ones. They were omitted, and that is exactly
        # where the drift an audit planted survived: the fields said 1..2 while the prose said
        # 0 to 2 and nothing compared them.
        for number in (entry["adjacent_pairs"], entry["runs"], lo, hi, nlo, nhi):
            assert re.search(rf"\b{number}\b|\b{_WORDS.get(number, number)}\b", prose), (
                f"{key}: the structured fields say {number} and the prose measurement never "
                f"mentions it — one of the two has been edited alone")


def test_each_live_only_entrys_blocker_set_is_pinned_from_outside_the_entry():
    """F3, and the reason it is a real hole rather than a tidiness point.

    An audit deleted one blocker NAME from an entry's own tuple and got 32 passed, zero failures,
    because every test iterated whatever the entry listed. The trigger this whole structure exists
    for — wire the scrollback, the predicate stops holding, the test fails, re-measure — is
    disarmed by a one-line deletion made by exactly the person doing the wiring. Pinning the set
    from outside means shrinking it fails, and so does silently growing it.
    """
    assert set(LIVE_ONLY_EXPECTED_BLOCKERS) == set(LIVE_ONLY_OPEN), (
        "every live-only record needs a pinned blocker set, and a pinned set with no record is a "
        "leftover: " + str(set(LIVE_ONLY_EXPECTED_BLOCKERS) ^ set(LIVE_ONLY_OPEN)))
    for key, expected in sorted(LIVE_ONLY_EXPECTED_BLOCKERS.items()):
        listed = frozenset(LIVE_ONLY_OPEN[key]["blocked_offline_by"])
        assert listed == expected, (
            f"{key}: the entry lists {sorted(listed)} but the pinned set is {sorted(expected)}. "
            f"Removing a blocker means claiming the offline harness can now see this defect — "
            f"re-measure it and move the entry, do not shorten the list. Adding one means a new "
            f"reason was found, which belongs in both places.")
        assert expected <= set(LIVE_ONLY_BLOCKERS), (
            f"{key}: the pinned set names a blocker with no predicate")


def _evidence() -> dict:
    import gzip as _gzip
    return json.loads(_gzip.open(_LIVE_EVIDENCE, "rt", encoding="utf-8").read())


def _growing_prefix_counts(sections, rig=None) -> tuple:
    """``(adjacent, all_pairs)`` over the assistant sections of one chat, BY CALLING THE RIG.

    This used to re-implement the startswith test locally, under a docstring claiming it was "the
    SAME test the rig uses". It stopped being true the moment the rig's formula changed, and an
    audit found the consequence: the rig shipped a bar that excluded every non-adjacent pair in
    this fixture while these assertions — reading a private copy of the old rule — stayed green.
    The record and the code could not contradict each other because nothing ran one against the
    other. A duplicated rule is a rule that drifts, and this one drifted the same day it was
    duplicated.
    """
    rig = rig or _rig()
    asst = [s["text"] for s in sections if s["role"] == "assistant" and s["text"]]
    pairs = rig._growing_prefix_pairs(asst)
    adjacent = sum(1 for i, j in pairs if j == i + 1)
    return adjacent, len(pairs)


def test_the_committed_live_evidence_is_intact_and_carries_no_host_paths():
    """The fixture is the evidence now, so it gets the treatment evidence gets: a digest over its
    own payload, and a check that sanitizing actually happened. A fixture that quietly carried the
    operator's paths into the repo would be a worse outcome than the citation it replaced."""
    body = _evidence()
    digest = hashlib.sha256(
        json.dumps(body["chats"], sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
    assert digest == body["sha256"], (
        "the committed live evidence does not match its own sha256 — it was edited by hand rather "
        "than rebuilt with scripts/pack_live_evidence.py, and a hand-edited measurement is the "
        "thing this fixture exists to stop")
    for chat in body["chats"]:
        assert chat["sections"], f"{chat['chat_id']}: packed with no sections"
        for sec in chat["sections"]:
            assert "/srv/" not in sec["text"] and "/home/" not in sec["text"], (
                f"{chat['chat_id']}: a host path survived sanitizing: {sec['text'][:80]!r}")


#: Real boot screens, from the sweep that found this gap — each one an artifact the collector
#: happily drove six protocol steps into.
NOT_READY_SCREENS = (
    ("antigravity", "Welcome to the Antigravity CLI. You are currently not signed in.\n\n"
                    " Select login method:\n > 1. Google OAuth\n   2. Use a Google Cloud project"),
    ("antigravity-oauth", "Your browser should open automatically. If not:\n"
                          "https://accounts.google.com/o/oauth2/auth?client_id=x&state=y"),
    ("antigravity-rejected", 'Got an error: token exchange failed: oauth2: "invalid_grant"'),
    ("kimi", "  Migrate from kimi-cli\n\n  Migrate chat sessions too? (they are bulky)"),
    ("kimi-erofs", "Error: [internal] EROFS: read-only file system, open "
                   "'/tmp/x/ws/.kimi-code/credentials/kimi-code.json.tmp.2'"),
    ("grok", "Not signed in. To authenticate without a browser, run: grok login --device-code"),
    ("claude", "Not logged in · Please run /login"),
)


@pytest.mark.parametrize("label,screen", NOT_READY_SCREENS, ids=[n for n, _s in NOT_READY_SCREENS])
def test_the_collector_refuses_to_drive_a_pane_that_is_not_ready(label, screen):
    """THE TRUST-DIALOG DEFECT ONE LEVEL UP, and the sweep hit it three times.

    `_confirm_trust` used to return True meaning "we sent Enter" rather than "the dialog is gone".
    The collection had the same gap at the whole-journey level: it reported six steps because it
    SENT six, not because any landed. So a login prompt produced an artifact that reads as data —
    12 screens, a manifest with six steps, enforced=True, geometry, confinement recorded — and the
    only signal that it was not a journey was a number nobody had a floor for.

    Every screen here is REAL, from the sweep that found it.
    """
    spec = importlib.util.spec_from_file_location("rig_readiness", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        assert mod._not_ready_reason(screen), (
            f"{label}: the collector would drive the six protocol steps into this screen and "
            f"write a corpus from it")
    finally:
        sys.modules.pop(spec.name, None)


#: What every REAL capture in the sweep produced. The boot gate is a denylist and cannot be
#: complete; this is the property that covers the causes it has not met.
SWEEP_TOOL_ROWS = {"claude": 161, "codex": 46, "hermes": 538, "opencode": 11, "qwen": 12,
                   "antigravity": 0, "kimi": 0}


def test_a_capture_with_no_tool_row_is_refused_after_the_run():
    """THE POSITIVE FLOOR, and the property was CHOSEN BY MEASUREMENT rather than by reasoning.

    A longer `_NOT_READY` list is the wrong fix — this run has established that twice, with the
    credential-name denylist and the blocker substring predicates, both repaired by adding the
    property instead of more patterns. An audit named nine ordinary not-ready states the list
    misses, two of which this codebase has already been bitten by.

    AND THE OBVIOUS PROPERTY DOES NOT WORK. "The journey's markers appear in the capture" is the
    check I made BY HAND when I called kimi a bad capture, and against the seven real captures it
    does not discriminate: blocked antigravity shows 5 of 6 step texts and the snake filename,
    because the rig TYPES them and the pane echoes them on a login screen as readily as on a
    prompt. That is the sent-versus-landed trap inside the check meant to catch it.

    What discriminates is the journey's own guarantee: the snake steps make the CLI create, modify
    and delete a file, so a capture that ran them carries TOOL rows — exactly, on all seven.
    """
    spec = importlib.util.spec_from_file_location("rig_journey_floor", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        # a capture whose rows carry a real tool shape passes; one with only prose does not
        ran = ["I made the change.", "  ⎿ \xa0Wrote 59 lines to snake_zq.py", "Done."]
        assert not mod._no_journey_reason(ran)
        for blocked in (["Welcome. You are currently not signed in.", " > 1. Google OAuth"],
                        ["  Migrate from kimi-cli", "  Migrate chat sessions too?"],
                        ["say hi", "hi", "now create snake_zq.py"],   # markers echoed, nothing ran
                        []):
            assert mod._no_journey_reason(blocked), (
                f"a capture with no tool row was accepted as a journey: {blocked!r}")
    finally:
        sys.modules.pop(spec.name, None)


def test_the_collector_actually_CALLS_the_two_gates():
    """Found by a revert that did not bite: gutting the call site in `collect()` left all 59 tests
    green, because exercising it needs a live pane and every test here drives the FUNCTIONS.

    So the call is checked in the source — and against CODE, not prose, using the same splitter
    built when a blocker predicate could keep holding on a comment alone. A gate nothing calls is
    the shape this whole pass is about.
    """
    code, prose = _rig_code_and_prose()
    # THE ARGUMENT TOO, not just the name. A revert that dropped `manifest["steps"]` from the call
    # left the per-step check silently unreachable and all 62 tests green — the second time this
    # pass that a call site was covered only by its own function's tests.
    assert '_no_journey_reason(shots, manifest["steps"])' in code, (
        "collect() calls _no_journey_reason WITHOUT the per-step evidence, so the check that "
        "catches a death mid-run degrades to the tool-row floor that only catches a death before "
        "the first tool call")
    for call in ("_not_ready_reason(", "_no_journey_reason("):
        uses = code.count(call)
        assert uses >= 2, (
            f"{call} appears {uses} time(s) in the rig's CODE — it is defined but never called, "
            f"or called once and not from collect(). A gate nothing invokes is not a gate.")
        assert call in code and code.count("status=\"BLOCKED\"") >= 2, (
            "a gate fires without writing status=BLOCKED into the manifest, so a blocked run "
            "would leave an artifact that still reads as a collection")


#: Where the FIRST tool row arrives in each real capture, as a fraction of the run. Measured by an
#: audit and kept because it is the argument for the per-step check: a capture truncated one screen
#: past its first tool row still clears the tool-row floor, and for claude that is 12% of the run.
FIRST_TOOL_ROW_AT = {"claude": (5, 50), "codex": (6, 36), "hermes": (40, 182),
                     "opencode": (10, 20), "qwen": (27, 46)}


def test_the_tool_row_floor_alone_would_pass_a_run_that_died_early():
    """WHY THE PER-STEP CHECK EXISTS, executed rather than asserted in a comment.

    "At least one tool row somewhere in the capture" is roughly step one of six. Truncate each
    real capture one screen past its first tool row and every one still clears that floor — for
    claude, a run that died 12% in. A rate limit, a crash or a token expiry after `hi_box` would
    produce a corpus that cleared the gate and read as data, which is the failure the gate was
    built to stop, moved later in the run. My own comment claimed it "covers every cause"; it
    covered the causes that strike before the first tool call.
    """
    spec = importlib.util.spec_from_file_location("rig_early_death", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        truncated = ["prose", "  ⎿ \xa0Wrote 59 lines to snake_zq.py"]     # one tool row, then dead
        assert not mod._no_journey_reason(truncated), (
            "the tool-row floor is meant to PASS this — that is the point being made")
        steps = [{"key": "hi_box", "text_in_ring": True},
                 {"key": "hi_tty", "text_in_ring": True},
                 {"key": "snake_create", "text_in_ring": False},
                 {"key": "snake_modify", "text_in_ring": False},
                 {"key": "snake_delete", "text_in_ring": False},
                 {"key": "story", "text_in_ring": False}]
        why = mod._no_journey_reason(truncated, steps)
        assert why and "snake_create" in why, (
            f"the same capture with its per-step evidence must be BLOCKED and name the step that "
            f"died: {why!r}")
    finally:
        sys.modules.pop(spec.name, None)


def test_a_run_that_stalls_mid_journey_is_caught_by_the_late_span_check():
    """THE THIRD FAILURE MODE: produced some of it and stopped.

    The first two checks catch "never received it" and "received it and produced nothing at all" —
    three for three on what this sweep actually met. An audit measured the case they miss: a CLI
    that completes snake_create then STALLS while the loop keeps sending. `text_in_ring` reports
    True for every step regardless, because a terminal echoes typed text whether or not the CLI
    acts on it, and tool rows exist from the step that did run. Truncating each real capture one
    screen past its first tool row passed BOTH.

    THE PROPERTY THE AUDIT PROPOSED DOES NOT WORK, and that was measured rather than argued: the
    last step's span is recorded as ending at the capture's end, so "the last step reaches the
    end" is true by construction — for the blocked captures too. A check that cannot fail.

    What discriminates is tool activity inside the span of the LAST TWO steps: 99/8/238/9/9 on the
    five real journeys, 0 on both blocked captures, and 0 on every one of the five truncations.
    """
    spec = importlib.util.spec_from_file_location("rig_stall", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        tool = "  ⎿ \xa0Wrote 59 lines to snake_zq.py"
        steps = [{"key": k, "text_in_ring": True, "screens": [i * 2, i * 2 + 2]}
                 for i, k in enumerate(("hi_box", "hi_tty", "snake_create", "snake_modify",
                                        "snake_delete", "story"))]
        # RAN TO THE END: tool rows inside the final two spans (indices 8..12)
        ran = ["prose"] * 8 + [tool, "prose", tool, "prose"]
        assert not mod._no_journey_reason(ran, steps), mod._no_journey_reason(ran, steps)
        # STALLED after snake_create: every step echoed, tool rows only early
        stalled = ["prose"] * 4 + [tool, "prose"] + ["prose"] * 6
        why = mod._no_journey_reason(stalled, steps)
        assert why and "stop before the end" in why, (
            f"a run that produced tool rows early and then stalled was accepted: {why!r}")
    finally:
        sys.modules.pop(spec.name, None)


def test_the_last_step_reaching_the_end_is_true_by_construction():
    """Kept because it is why the check is what it is. The collector records the final step's span
    as ending at the capture's end, so asserting that would have been a check that cannot fail —
    it holds for antigravity and kimi too, which are the captures being refused."""
    import json as _json
    sweep = Path("/var/tmp/coder_2026-08-04_0001/sweep")
    if not sweep.is_dir():
        pytest.skip("the sweep's scratch captures are not on this host")
    for d in sorted(sweep.iterdir()):
        man = _json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        n = len(sorted((d / "screens").glob("*")))
        if not man.get("steps") or not n:
            continue
        assert (man["steps"][-1].get("screens") or [0, 0])[1] >= n, (
            f"{d.name}: the last step's span no longer ends at the capture's end — if the "
            f"collector changed, that property may now be worth asserting after all")


def test_the_per_step_evidence_discriminates_where_the_screen_span_does_not():
    """Measured across all seven real captures before choosing it. `text_in_ring` separates them —
    good 6/6, antigravity 2/6, kimi 5/6 — while the screen span grows for every step in all seven,
    blocked or not, so "the capture advanced" is not a signal."""
    spec = importlib.util.spec_from_file_location("rig_per_step", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        ran = [{"key": k, "text_in_ring": True, "screens": [i * 2, i * 2 + 2]}
               for i, k in enumerate(("hi_box", "hi_tty", "snake_create", "snake_modify",
                                      "snake_delete", "story"))]
        # A COMPLETE journey: tool rows reaching into the final two spans, so this exercises the
        # ring check rather than tripping the late-span one — an earlier version of this fixture
        # was a single tool row, which the late-span check (rightly) refused once it existed.
        tool = "  ⎿ \xa0Wrote 59 lines to snake_zq.py"
        rows = ["prose"] * 8 + [tool, "prose", tool, "prose"]
        assert not mod._no_journey_reason(rows, ran), mod._no_journey_reason(rows, ran)
        # one silent step is enough, wherever it falls — kimi's was snake_create, mid-run
        for i in range(len(ran)):
            one_silent = [dict(st, text_in_ring=(j != i)) for j, st in enumerate(ran)]
            why = mod._no_journey_reason(rows, one_silent)
            assert why and ran[i]["key"] in why, f"a silent {ran[i]['key']} was not caught"
    finally:
        sys.modules.pop(spec.name, None)


def test_the_journey_marker_check_would_NOT_have_discriminated():
    """Kept as a test because it is the reason the floor is what it is, and because I made this
    mistake by hand: the rig types each step's text, so the markers appear whether or not the CLI
    did anything with them. A future reader tempted to 'just check the markers' gets the
    measurement instead of the argument."""
    from chat_history import journey
    echoed_but_dead = " ".join(s.text for s in journey.subset(journey.RIG_SUBSET))
    spec = importlib.util.spec_from_file_location("rig_marker_check", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        assert journey.SNAKE in echoed_but_dead, "the protocol no longer names the snake file"
        assert mod._no_journey_reason([echoed_but_dead]), (
            "a capture that is nothing but the echoed step texts — every marker present, no tool "
            "row — must not pass as a journey")
    finally:
        sys.modules.pop(spec.name, None)


def test_a_real_journey_screen_is_not_mistaken_for_a_blocked_one():
    """The control. A gate that refuses everything collects nothing, and the marker list is
    substring-based — `state=` and `auth` are common enough that over-matching is the risk."""
    spec = importlib.util.spec_from_file_location("rig_readiness_ok", _RIG)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        for ok in ("● Read snake_zq.py\n  ⎿ Wrote 59 lines\n> ",
                   "Welcome back\n\n> try \"edit <filepath>\"\n? for shortcuts",
                   "I created snake_zq.py and it runs.\n\n│ >"):
            assert not mod._not_ready_reason(ok), f"a working pane was called blocked: {ok!r}"
    finally:
        sys.modules.pop(spec.name, None)


def test_the_sanitizer_scrubs_an_oauth_authorisation_url():
    """A real capture put a full Google authorize URL — code_challenge, state, redirect_uri — into
    the screens, because the collection was a login flow. Single-use PKCE rather than a standing
    secret, and that corpus was scratch; card 8a says sanitize before committing, and a login
    screen is exactly the capture that rule is for."""
    spec = importlib.util.spec_from_file_location(
        "pack_oauth", _PKG / "scripts" / "pack_live_evidence.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        raw = ("Your browser should open automatically. If not:\n"
               "https://accounts.google.com/o/oauth2/auth?client_id=abc&"
               "code_challenge=XyZ123abc&state=deadbeef&redirect_uri=https%3A%2F%2Fx")
        out = mod.scrub(raw)
        for leaked in ("XyZ123abc", "deadbeef", "client_id=abc"):
            assert leaked not in out, f"{leaked!r} survived sanitizing"
        assert "Your browser should open automatically" in out, "the surrounding prose was eaten"
    finally:
        sys.modules.pop(spec.name, None)


def test_the_sanitizer_catches_the_abbreviated_paths_a_banner_draws():
    """The lesson the fixture taught while being built, kept as a test.

    The first sanitizer scrubbed host paths by their exact roots — derived at runtime, which the
    suite requires — and it missed the one path in the corpus that mattered: qwen's banner prints
    its cwd ELIDED, `/srv/.../.train-worktrees/<run>/sandbox`, and an exact-root rule cannot match
    a path the renderer rewrote before anyone saw it. Both shapes are asserted here, along with
    the credential rules, because a sanitizer is only ever tested by what it lets through.
    """
    spec = importlib.util.spec_from_file_location(
        "pack_live_evidence", _PKG / "scripts" / "pack_live_evidence.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    try:
        spec.loader.exec_module(mod)
        home = str(Path.home())
        for raw in (f"{home}/.ssh/id_ed25519",
                    "/srv/.../.train-worktrees/2026-08-04_0001/sandbox",
                    "/home/someone-else/notes.txt"):
            assert "<PATH>" in mod.scrub(raw) and raw not in mod.scrub(raw), raw
        assert "sk-canary-abcdefgh" not in mod.scrub("key sk-canary-abcdefgh here")
        assert "hunter2" not in mod.scrub("password=hunter2")
        assert mod.scrub("REPEAT_qwen_4417") == "REPEAT_qwen_4417", (
            "the journey's own markers are the content being measured and must survive verbatim")
    finally:
        sys.modules.pop(spec.name, None)


def test_the_live_only_numbers_are_RECOUNTED_from_the_committed_evidence():
    """THE FIX FOR "the durable evidence is not pinned by the gate".

    Every number in the qwen record is derived here rather than asserted: the fixture is replayed
    through the same startswith rule the rig uses, and the record has to equal what comes out. The
    old guard checked that a chat id was SHAPED like a chat id, so a nonexistent one passed — and
    the counts beside it were unfalsifiable by anything in the repository.
    """
    key = ("qwen", "no growing-prefix assistant duplicates")
    entry = LIVE_ONLY_OPEN[key]
    body = _evidence()
    packed = [c["chat_id"] for c in body["chats"]]
    assert sorted(packed) == sorted(entry["chats"]), (
        f"the record cites {sorted(entry['chats'])} and the committed evidence holds "
        f"{sorted(packed)} — re-pack with scripts/pack_live_evidence.py, or the citation is "
        f"pointing at something nobody can read")
    assert entry["runs"] == len(packed)

    adjacent, all_pairs, non_adjacent = set(), [], []
    for chat in body["chats"]:
        adj, allp = _growing_prefix_counts(chat["sections"])
        adjacent.add(adj)
        all_pairs.append(allp)
        non_adjacent.append(allp - adj)
    assert adjacent == {entry["adjacent_pairs"]}, (
        f"the record says {entry['adjacent_pairs']} adjacent pairs on EVERY run; the evidence "
        f"says {sorted(adjacent)}. If the constancy has broken, the record has to stop claiming "
        f"it — that constancy is what makes the all-pairs identity checkable at all")
    assert entry["all_pairs_range"] == (min(all_pairs), max(all_pairs)), (
        f"all_pairs_range {entry['all_pairs_range']} vs the evidence's "
        f"{(min(all_pairs), max(all_pairs))}")
    assert entry["non_adjacent_range"] == (min(non_adjacent), max(non_adjacent)), (
        f"non_adjacent_range {entry['non_adjacent_range']} vs the evidence's "
        f"{(min(non_adjacent), max(non_adjacent))}")


def test_the_evidence_shows_the_defect_it_is_evidence_of():
    """A fixture full of clean chats would satisfy every equality above and prove nothing. The
    defect has to be VISIBLE in what was committed: at least one run with a non-adjacent pair the
    rig's adjacent-only formula cannot see, which is the entry's whole reason for existing."""
    seen_non_adjacent = 0
    for chat in _evidence()["chats"]:
        adj, allp = _growing_prefix_counts(chat["sections"])
        assert adj > 0, f"{chat['chat_id']}: no growing-prefix pair at all — is this the right run?"
        seen_non_adjacent += allp - adj
    assert seen_non_adjacent > 0, (
        "no committed run carries a NON-ADJACENT growing-prefix pair, so the evidence cannot "
        "support the blocker 'the rig's formula is adjacent-only'")


#: The offsets at which kimi's growing-prefix defect is ABSENT. The recorded finding is "phase 1
#: only", and half of that claim is that the other three are clean — so this tuple is the half a
#: shrink deletes silently. Emptying it left 47 passed and zero failures: the sabotage gate kept
#: its name and its first assertion (phase 1 is dirty) while the part proving the defect is
#: PHASE-SPECIFIC disappeared.
#:
#: ALL FOUR SINCE 2026-08-09. The pos_base alignment in store.sync_messages healed the phase-1
#: pair (run 2026-08-04_0001), and this tuple now pins the FIXED claim: kimi's shipped replay is
#: clean at every production offset. A phase going dirty again fails the consumer-only test's
#: re-measurement assert, and the failure says to re-measure the table — not to shrink this.
_KIMI_CLEAN_PHASES = (0, 1, 2, 3)


def test_the_clean_phases_are_still_all_four():
    """A shrink here is not a smaller test, it is a different claim.

    The tuple used to be (0, 2, 3): the clean half of kimi's PRODUCTION_CADENCE_OPEN entry,
    "phase 1 ONLY (2 duplicates)". The fix retired the entry, and the tuple now pins the
    stronger claim — clean at EVERY production offset — so a regression at any offset has
    nowhere to hide: the constant IS the expectation, and it covers PRODUCTION_PHASES exactly.
    """
    assert tuple(PRODUCTION_PHASES) == tuple(_KIMI_CLEAN_PHASES), (
        f"_KIMI_CLEAN_PHASES {_KIMI_CLEAN_PHASES} no longer covers every production offset "
        f"{PRODUCTION_PHASES}. kimi's shipped replay is recorded clean at all four since the "
        f"pos_base fix (2026-08-09); an offset that goes dirty again changes the finding — "
        f"re-measure the table and the Phase 6 evidence, do not shrink this tuple.")


def test_the_coverage_document_carries_the_same_numbers_as_the_record():
    """THE CROSS-CHECK, and it is here because the drift was real.

    The coverage table said "THREE growing-prefix pairs" while this record said three or four,
    and a recount across all five chats says the honest range is 2 to 4 — so at the moment an
    audit compared them, both were wrong and neither was checked. The sentence is generated from
    the record, so the document and the data cannot disagree without this failing.
    """
    if not _COVERAGE_DOC.is_file():
        pytest.skip("the coverage document is an internal record that the public tree does not ship")
    doc = _COVERAGE_DOC.read_text(encoding="utf-8")
    for key, entry in sorted(LIVE_ONLY_OPEN.items()):
        sentence = _coverage_sentence(entry)
        assert sentence in doc, (
            f"{key}: {_COVERAGE_DOC.name} must carry the record's own numbers verbatim — "
            f"expected the sentence {sentence!r}. Update the document, or if the numbers changed, "
            f"re-measure and update the record first.")
        # EVERY copy, not just one. The document states these numbers twice — once in the table
        # row and once in the caveat below it — and the first version of this test only required
        # the sentence to appear somewhere, so editing one copy left the gate green. That is the
        # same shape as the record that lived inside another entry's prose: checked by reading.
        for found in re.findall(r"\d+ adjacent growing-prefix pairs on every one of \d+ live "
                                r"runs, all-pairs \d+ to \d+", doc):
            assert found == sentence, (
                f"{key}: {_COVERAGE_DOC.name} states these numbers in more than one place and "
                f"they disagree — {found!r} vs the record's {sentence!r}")
        # THE OBLIGATION MUST ATTACH TO THE STRONGER CLAIM, and it attached to the weaker one.
        # This was a disjunction: `cause_status != "hypothesis" or "hypothesis" in doc`. Flipping
        # the single entry to "diagnosed" — the STRONGER statement, that somebody found the cause
        # — satisfied the first disjunct and discharged the test entirely, with no evidence added
        # anywhere: 47 passed, zero failures. An upgrade cost LESS than the claim it replaced.
        if entry["cause_status"] == "hypothesis":
            assert "hypothesis" in doc.lower(), (
                f"{key}: the cause is a HYPOTHESIS and the document does not say so anywhere — a "
                f"cause stated as fact is how a plausible guess outlives the fix that falsifies "
                f"it")
        else:
            diagnosis = str(entry.get("diagnosis") or "")
            assert len(diagnosis) > 120, (
                f"{key}: cause_status is {entry['cause_status']!r} — a claim that somebody FOUND "
                f"the cause — and there is no `diagnosis` field saying where it was instrumented "
                f"and what was observed. Upgrading from `hypothesis` must cost more evidence than "
                f"the weaker claim, not less; if the cause is still inferred, say `hypothesis`.")
            assert entry["cause"] in doc or diagnosis[:60] in doc, (
                f"{key}: the diagnosis is recorded here and nowhere the coverage document's "
                f"readers will see it")


#: Small numbers get written as words in prose as often as digits; the agreement test accepts
#: either rather than forcing the record's sentences to read like a spreadsheet.
_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven",
          8: "eight", 9: "nine", 10: "ten"}


def test_a_live_only_record_is_not_hidden_inside_another_entrys_prose():
    """THE AUDIT FINDING, turned into a gate.

    qwen's record was a paragraph inside kimi's PRODUCTION_CADENCE_OPEN value. The map is read by
    KEY, so an auditor stripped the paragraph at runtime and all 28 tests still passed. This
    asserts the two structures stay separate: a CLI that has a live-only record must not also be
    described in someone else's string, because the string is not checked by anything.
    """
    import re as _re
    for (cli, _check) in LIVE_ONLY_OPEN:
        for other_key, text in PRODUCTION_CADENCE_OPEN.items():
            if other_key[0] == cli:
                continue                      # its own entry may of course name it
            # A one-line POINTER is fine and wanted — it is how a reader finds the real record.
            # A DESCRIPTION is not. Sentences that name LIVE_ONLY_OPEN are pointers by
            # construction, so they are removed before asking whether anything is left.
            body = " ".join(s for s in _re.split(r"(?<=\.)\s+", text)
                            if "LIVE_ONLY_OPEN" not in s)
            assert cli not in body, (
                f"{cli}'s live-only record is being described inside {other_key}'s value, which "
                f"no test reads — an auditor deleted exactly such a paragraph at runtime and all "
                f"28 tests still passed. Put the content in LIVE_ONLY_OPEN and leave a pointer "
                f"sentence that names LIVE_ONLY_OPEN.")


#: The five NON-WAIVABLE categories of acceptance item 5, by the card's own words, mapped to the
#: check that implements each. REQUIRED is a tuple in this file and nothing outside it pinned its
#: CONTENTS — measured: deleting "no user turn this run did not send", the FABRICATION category,
#: left 43 passed and zero failures, and with the name gone the waiver guard below stops firing
#: for it entirely. The protection was exactly as strong as a list nothing checked.
_NON_WAIVABLE_CATEGORIES = {
    "missing-turn": "every step is a user turn, in order",
    "identical-repeat": "the repeated 'hi' is TWO turns, one per door",
    "fabrication": "no user turn this run did not send",
    "growing-prefix": "no growing-prefix assistant duplicates",
    "stream-ownership": "the conversation carries no tool/code ROWS",
}


def test_every_non_waivable_category_is_still_REQUIRED():
    """REQUIRED is the file's own definition of what may never be waived, and it was unpinned.

    Acceptance item 5 names five categories — missing-turn, identical-repeat, fabrication,
    growing-prefix, stream-ownership — and the grading loop reads
    ``elif name in REQUIRED or name not in limits``. Drop a name from REQUIRED and add it to a
    CLI's KNOWN_LIMITS and NEITHER disjunct holds, so a failing non-waivable check is never
    appended to `broke` and the suite passes. The staleness assert cannot catch it either: that
    fires only for checks now PASSING, and a genuinely failing one is not in that set.
    """
    for category, check in sorted(_NON_WAIVABLE_CATEGORIES.items()):
        assert check in REQUIRED, (
            f"the {category} category's check {check!r} is no longer in REQUIRED, so it can be "
            f"put in a CLI's KNOWN_LIMITS and waived. Acceptance item 5 lists these five as "
            f"non-waivable; a check leaves REQUIRED only if the CARD stops requiring it.")
    assert "every step carries the provenance of the door it came through" in REQUIRED, (
        "provenance is not one of the five and is not waivable either — a turn whose door is "
        "wrong is a turn attributed to the wrong person")


#: The complete set of allowlisted (cli, check) limitations. DELIBERATELY REDUNDANT with
#: KNOWN_LIMITS itself, exactly as LIVE_ONLY_EXPECTED_BLOCKERS is with its entries: the module
#: docstring claims this map "cannot quietly grow" and nothing implemented that half. Measured —
#: an invented entry, for a check name that does not even exist, left 43 passed and zero failures.
#: The staleness assert only catches an entry whose check has started PASSING; one for a check
#: that is failing, or that no rig check ever emits, sits there indefinitely.
KNOWN_LIMITS_EXPECTED = frozenset({
    ("grok", "the snake file reached the code_history store"),
    ("qwen", "the snake file reached the code_history store"),
})


def test_known_limits_cannot_quietly_grow(rig, capsys):
    """The half of this file's own claim that was never implemented.

    Two properties, because either alone leaves a door open: the SET is pinned from outside, so
    adding an entry under time pressure fails here rather than passing quietly; and every check
    named must be a check the rig actually EMITS, so an entry for a misspelled or invented name
    cannot sit forever looking like documentation.
    """
    listed = frozenset((cli, check) for cli, limits in KNOWN_LIMITS.items() for check in limits)
    assert listed == KNOWN_LIMITS_EXPECTED, (
        f"KNOWN_LIMITS changed: added {sorted(listed - KNOWN_LIMITS_EXPECTED)}, removed "
        f"{sorted(KNOWN_LIMITS_EXPECTED - listed)}. An allowlist that can grow silently is a "
        f"waiver mechanism; adding an entry is a decision that belongs in the log, and removing "
        f"one means the limitation was fixed and both places should say so.")
    real_checks = set(_replay_checks(rig, "claude", every=1, phase=0, capsys=capsys))
    for cli, check in sorted(listed):
        assert check in real_checks, (
            f"KNOWN_LIMITS allows {cli}/{check!r}, which no rig check emits — a misspelling or an "
            f"invented name allowlists nothing and documents nothing, and nothing else notices")


def test_known_limits_cannot_waive_a_required_check():
    """The allowlist is for CLI RENDERING facts, never for the card's own requirements."""
    for cli, limits in KNOWN_LIMITS.items():
        bad = sorted(set(limits) & set(REQUIRED))
        assert not bad, (f"{cli}: KNOWN_LIMITS may not waive {bad} — that is required behaviour, "
                         f"not a property of the CLI's screen")


@pytest.mark.parametrize("cli", _corpora() or ["<no corpus>"])
def test_three_streams_hold_against_the_live_corpus(cli, rig, tmp_path, capsys):
    """Per CLI, over its own captured screens: each protocol step is a user turn exactly once
    with the right ingress source (including the repeated "hi" as TWO turns, one per door), no
    user turn the run did not send, one section per assistant reply with no growing prefixes,
    tool calls in the tool_calls store, the snake file in the code_history store, and no tool or
    code ROW anywhere in the conversation."""
    if cli == "<no corpus>":
        pytest.fail("no packed corpus found under tests/fixtures/cli_corpus")

    limits = KNOWN_LIMITS.get(cli, {})
    broke, ever_passed = [], set()
    for phase in _PHASES:

        class _Args:
            corpus = str(_CORPUS)
            cols, rows = 122, 43
            pack_to = None
            every = 1           # every captured frame — the strictest reading
            phase = 0
            force_arm = False   # test what SHIPS: a disarmed kind stays disarmed

        _Args.phase = phase
        rig.replay(cli, _CORPUS, _Args())
        out = capsys.readouterr().out
        results = {}
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("[PASS] ") or line.startswith("[FAIL] "):
                results[line[7:].split(" — ")[0]] = (line.startswith("[PASS] "), line)
        assert results, f"the rig printed no checks for {cli} at phase {phase}:\n{out}"
        for name, (ok, line) in results.items():
            if ok:
                ever_passed.add(name)
            elif (cli, name) in STREAM_OWNERSHIP_OPEN:
                continue          # recorded and pinned by its own test — see the map above
            elif name in REQUIRED or name not in limits:
                broke.append(f"phase {phase}: {line}")

    assert not broke, (f"{cli}: checks failed that may not fail:\n  " + "\n  ".join(broke))
    # A limitation that has started passing at EVERY phase is fixed — delete its entry, or the
    # next regression hides behind it.
    stale = sorted(n for n in limits if n in ever_passed)
    assert not stale, (f"{cli}: listed in KNOWN_LIMITS but now passing — delete the entry so the "
                       f"limitation cannot come back unnoticed: {stale}")


def _replay_checks(rig, cli, *, every, phase, capsys, force_arm=False, no_consumer=False,
                   consumer_only=False, notes=None):
    """Run one replay and return ``{check name: (ok, line)}``.

    ``notes`` — if a list is passed, the rig's non-check ``·`` note lines are appended to it. The
    door-state note is the only record of which CONFIGURATION a row was measured under, and an
    evidence table that cannot say that is a table of unlabelled numbers.
    """
    class _Args:
        corpus = str(_CORPUS)
        cols, rows = 122, 43
        pack_to = None

    _Args.every, _Args.phase = every, phase
    _Args.force_arm, _Args.no_consumer, _Args.no_sendbox = force_arm, no_consumer, False
    _Args.consumer_only = consumer_only
    rig.replay(cli, _CORPUS, _Args())
    out = capsys.readouterr().out
    results = {}
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("[PASS] ") or line.startswith("[FAIL] "):
            results[line[7:].split(" — ")[0]] = (line.startswith("[PASS] "), line)
        elif notes is not None and line.startswith("· "):
            notes.append(line[2:])
    assert results, f"the rig printed no checks for {cli} at every={every} phase={phase}:\n{out}"
    return results


@pytest.mark.parametrize("cli", _corpora() or ["<no corpus>"])
def test_production_cadence_holds_at_every_sampling_phase(cli, rig, capsys):
    """ROW 2 of the cadence matrix: every=4, phases 0-3. No privileged offset.

    The live sweep fires every ~8 s over a ~2 s capture cadence, so it sees roughly every 4th
    frame — and WHICH 4th is pure timing. A result that holds only at offset 0 describes one
    lucky alignment, not the product ("claude is clean at production cadence" survived three
    reports before an auditor tried offset 2 and found it dirty — the measured counts are in
    ``_FORCE_ARMED_CLAUDE_TURNS``, and offset 2 is TEN, not the nine this line used to carry).
    """
    if cli == "<no corpus>":
        pytest.fail("no packed corpus found under tests/fixtures/cli_corpus")
    limits = KNOWN_LIMITS.get(cli, {})
    broke, seen_open = [], set()
    for phase in PRODUCTION_PHASES:
        for name, (ok, line) in _replay_checks(
                rig, cli, every=PRODUCTION_EVERY, phase=phase, capsys=capsys).items():
            if (cli, name) in PRODUCTION_CADENCE_OPEN:
                if not ok:
                    seen_open.add((cli, name))   # recorded, still failing — see the map above
                continue
            if (cli, name) in STREAM_OWNERSHIP_OPEN:
                continue          # recorded at the exhaustive row, pinned by its own test
            if not ok and (name in REQUIRED or name not in limits):
                broke.append(f"every={PRODUCTION_EVERY} phase={phase}: {line}")
    assert not broke, (f"{cli}: production cadence failed:\n  " + "\n  ".join(broke))
    # An open defect that has stopped failing at EVERY offset is fixed: delete its entry, or
    # the next regression hides behind it. Asserted, not left to a comment.
    stale = sorted(name for (open_cli, name) in PRODUCTION_CADENCE_OPEN
                   if open_cli == cli and (open_cli, name) not in seen_open)
    assert not stale, (f"{cli}: listed in PRODUCTION_CADENCE_OPEN but no longer failing at any "
                       f"offset — delete the entry: {stale}")


#: THE CARD'S PHASE 6 CONFIGURATION: the screen-derived direct-terminal door disarmed, so the
#: ledger consumer is the SOLE identity source for terminal turns. Six of the eight profiles ship
#: ARMED, so for those the shipped replay reads two lanes at once and cannot answer the question
#: retirement turns on. `--consumer-only` is the inverse of `--force-arm` and exists for this.
#:
#: MEASURED at 6d8265e, 3 identical repeats, 8 CLIs x {exhaustive} u {every=4, phases 0-3}:
#: disarming the USER door moves the ASSISTANT growing-prefix defect rather than removing it.
#: kimi is dirty at phase 1 shipped and CLEAN there disarmed, while phases 0 and 3 go the other
#: way; opencode flips dirty at the exhaustive row. Consumer-only is therefore NOT strictly
#: cleaner, which is exactly what a human deciding retirement needs to know and the opposite of
#: what "the consumer is the trustworthy lane" would predict.
#:
#: The mechanism is item 6's: assistant position is ``base + user_seen`` off the VISIBLE WINDOW,
#: so removing screen-derived user turns shifts every assistant position and changes whether
#: replace-on-grow fires. Two lanes that should be independent are coupled through position.
#:
#: RE-MEASURED 2026-08-09 with item 6 landed: the pos_base alignment keeps the assistant
#: position on the STORED sequence when the consumer runs ahead of the screen, and the shipped
#: side is now clean at ALL FOUR phases (its entry in PRODUCTION_CADENCE_OPEN retired the same
#: day). The consumer-only side still moves the defect — kimi dirty at phases 0 and 3, opencode
#: at exhaustive — because with the screen door disarmed there is no visible user sequence to
#: align to and the positions come from the assistant-only branch. The coupling the retirement
#: decision turns on is still open, from one lane instead of two.
_KIMI_GROWING_PREFIX_DIRTY_PHASES = {False: set(), True: {0, 3}}    # {consumer_only: phases}


def test_consumer_only_disarms_the_door_for_a_cli_that_ships_armed(rig, capsys):
    """``--consumer-only`` must actually disarm the door, not merely be asked to.

    THE HAZARD IS A SILENT NO-OP. This flag's whole output is an evidence table, and a flag that
    sets nothing produces a table of shipped-configuration rows wearing a consumer-only label —
    every row plausible, every row answering a different question than the one it claims. That is
    unfalsifiable by inspection, which is why it is asserted here.

    The rig reads its door-state note from ``ingress.direct_armed`` AT REPLAY TIME rather than
    from the flag it was passed, so deleting the ``CHAT_HISTORY_DIRECT_TERMINAL_KINDS = ()``
    assignment leaves this note saying ARMED and this test red. A note rendered from ``args``
    would have stayed green through exactly that deletion — the ninth name-bound check on this
    card was that shape, and an evidence table is where it would do the most damage.
    """
    from observatory import config       # the rig fixture put the package on sys.path
    armed_by_default = sorted(set(_corpora()) & {str(k).strip().lower()
                                                 for k in config.DEFAULT_DIRECT_TERMINAL_KINDS})
    assert armed_by_default, (
        "no corpus CLI ships with the direct-terminal door armed, so this test is measuring "
        "nothing — DEFAULT_DIRECT_TERMINAL_KINDS and the corpus set have stopped overlapping")
    cli = armed_by_default[0]

    shipped, disarmed = [], []
    _replay_checks(rig, cli, every=PRODUCTION_EVERY, phase=0, capsys=capsys, notes=shipped)
    _replay_checks(rig, cli, every=PRODUCTION_EVERY, phase=0, capsys=capsys,
                   consumer_only=True, notes=disarmed)

    def door(notes):
        hit = [n for n in notes if n.startswith("screen-derived direct-terminal door:")]
        assert len(hit) == 1, f"{cli}: expected exactly one door-state note, got {hit}"
        return hit[0].split(":", 1)[1].strip().split()[0]

    assert door(shipped) == "ARMED", (
        f"{cli} is in DEFAULT_DIRECT_TERMINAL_KINDS, so a shipped-configuration replay must "
        f"report its door ARMED; got {door(shipped)!r}. Either the default list changed or the "
        f"rig is no longer replaying the shipped configuration.")
    assert door(disarmed) == "DISARMED", (
        f"{cli}: --consumer-only left the door {door(disarmed)!r}. The flag was accepted and "
        f"changed nothing, so every row it labels is a shipped-configuration measurement.")


def test_consumer_only_changes_what_the_replay_finds(rig, capsys):
    """The configuration must have CONSEQUENCES, which is a different claim from setting a value.

    The test above proves the door closes. This one proves closing it matters: a flag that
    flipped a predicate nobody reads would pass there and still make the evidence worthless.

    kimi carries the measurement. Shipped, it is clean at every production phase since
    2026-08-09 — the pos_base fix retired its PRODUCTION_CADENCE_OPEN entry, and
    ``_KIMI_CLEAN_PHASES`` pins that. Disarmed, phases 0 and 3 go dirty instead: the position
    coupling is still there when the screen lane is gone. The defect moves; it does not go away.

    THIS TEST FAILED WHEN ITEM 6 LANDED, as its own docstring said it should, and the table was
    re-measured rather than the constant quietly edited. The same rule applies to the next move:
    arrive with a re-measurement of this table and an update to the Phase 6 evidence.
    """
    if "kimi" not in _corpora():
        pytest.fail("kimi's corpus is missing — this measurement cannot be re-derived without it")
    check = "no growing-prefix assistant duplicates"
    measured = {}
    for consumer_only in (False, True):
        measured[consumer_only] = {
            phase for phase in PRODUCTION_PHASES
            if not _replay_checks(rig, "kimi", every=PRODUCTION_EVERY, phase=phase,
                                  capsys=capsys, consumer_only=consumer_only)[check][0]}
    assert measured == _KIMI_GROWING_PREFIX_DIRTY_PHASES, (
        f"kimi's growing-prefix phases moved: measured {measured}, recorded "
        f"{_KIMI_GROWING_PREFIX_DIRTY_PHASES}. If item 6 landed, re-measure the whole "
        f"consumer-only table and update the Phase 6 evidence — do not just edit the constant.")
    assert measured[False] != measured[True], (
        "disarming the screen-derived door changed nothing about what the replay finds, so "
        "--consumer-only is a no-op by consequence even if it sets the config correctly")


#: FORCE-ARMED CLAUDE — ``{(every, phase): user turns}`` for six sends, measured at 2406d83.
#: This is the number two docstrings in this file used to carry as prose, as "nine", beside the
#: command that reproduces it. It was ten. A count a reader can RUN is the worst kind to leave
#: typed: when it disagrees they cannot tell a regression from prose that rotted, and this card
#: has already paid for that class twice (2a3a98d, b42c338).
#:
#: NOT A PRODUCT GATE, and it must never become one. Arming claude is a configuration the product
#: does not ship — the rig says so where --force-arm is defined, and grading a CLI by it would let
#: a disarmed CLI's fabrication read as a known limit of the shipped system. This pins a
#: MEASUREMENT the card asked for ("force-arming claude's own corpus yields ..."), nothing else.
#:
#: PHASE 1 IS CLEAN and that is the entire point of the cadence matrix: one offset is not a
#: measurement. Anyone who sampled only phase 1 would have concluded claude is safe to arm.
_FORCE_ARMED_CLAUDE_SENDS = 6
_FORCE_ARMED_CLAUDE_TURNS = {(1, 0): 14, (4, 0): 8, (4, 1): 6, (4, 2): 10, (4, 3): 11}


def test_the_force_armed_claude_counts_are_measured_not_typed(rig, capsys):
    """The counts the cadence docstrings cite must still be what the rig produces.

    THE HAZARD IS PROSE THAT ROTS BESIDE A REPRODUCING COMMAND. Both cadence docstrings told the
    reader to run ``cli_shape_rig.py --every/--phase`` and then stated a number that command had
    stopped producing. Deriving it here means the next drift fails a test instead of misleading
    whoever runs the command.

    A change here is NOT automatically a regression — force-arming is an investigation
    configuration and its numbers move when the parsers or the dedup move. It is a prompt to
    re-measure and re-word, which is what the two docstrings above now defer to.
    """
    if "claude" not in _corpora():
        pytest.fail("claude's corpus is missing — this measurement cannot be re-derived without it")
    measured = {}
    for (every, phase) in sorted(_FORCE_ARMED_CLAUDE_TURNS):
        checks = _replay_checks(rig, "claude", every=every, phase=phase, capsys=capsys,
                                force_arm=True)
        line = checks["every step is a user turn, in order"][1]
        hit = re.search(r"(\d+) user turns for (\d+) sends", line)
        assert hit, f"the rig's user-turn line no longer carries a count: {line!r}"
        assert int(hit.group(2)) == _FORCE_ARMED_CLAUDE_SENDS, (
            f"claude's corpus now has {hit.group(2)} sends, not {_FORCE_ARMED_CLAUDE_SENDS} — "
            f"every count in this table is per-six-sends and none of them carries over")
        measured[(every, phase)] = int(hit.group(1))
    assert measured == _FORCE_ARMED_CLAUDE_TURNS, (
        f"force-armed claude now measures {measured}, recorded {_FORCE_ARMED_CLAUDE_TURNS}. "
        f"Re-measure and re-word the two cadence docstrings that defer to this constant; do not "
        f"edit the constant alone, which is exactly how 'nine' outlived the ten that replaced it.")


def test_widening_phases_at_every_1_is_a_no_op(rig, capsys):
    """EXECUTED, not asserted in a comment: at every=1 all offsets are the same sequence.

    ``--phase`` is the offset OF the ``--every`` sampling. Adding phases to the exhaustive row
    would therefore run four identical passes and read as a 4x stronger gate. This test makes
    that claim falsifiable: if ``--phase`` ever starts meaning something at ``every=1``, it
    fails here instead of silently turning the matrix into one row run four times.
    """
    at0 = _replay_checks(rig, "hermes", every=1, phase=0, capsys=capsys)
    at2 = _replay_checks(rig, "hermes", every=1, phase=2, capsys=capsys)
    assert {k: v[0] for k, v in at0.items()} == {k: v[0] for k, v in at2.items()}, (
        "phase changed the result at every=1 — the exhaustive row's phases are no longer "
        "redundant and the matrix must be rebuilt")


# ============================================================================
# COUNTERFACTUAL GATES — the harness must be shown to FAIL
#
# Everything above is green. Green means nothing on its own: a harness that cannot go red is
# not a gate, it is a decoration, and this area's whole history is of green harnesses agreeing
# with the belief that built them. So each test below BREAKS one thing on purpose and requires
# the checks to catch it. If one of these starts passing, the corresponding guard has stopped
# working and every green result above is void.
# ============================================================================

#: STATUS: 7 of the card's 8. Item 6 — "`unknown` silently dropped" — has NO gate here, and
#: cannot have one yet: there is no `unknown` route in the product at all (it is Phase 4.1's
#: exhaustive assistant|tool|code|unknown partition). It is DEFERRED to land with 4.1, not
#: forgotten, and this comment exists because the first report said "seven counterfactual
#: gates" as though seven were the target. When 4.1 lands, add
#: `test_sabotage_an_unknown_span_silently_dropped_is_caught` here and delete this note.
#:
#: The CLI each sabotage is demonstrated on, and why that one. Kept explicit rather than run
#: over all eight: the point is to prove the harness CAN detect the break, and one CLI whose
#: clean run is unambiguous proves that faster than eight.
_SABOTAGE_CLI = "opencode"


def _required_failures(results, cli):
    """The REQUIRED checks that failed — the only ones a sabotage may be graded on."""
    limits = KNOWN_LIMITS.get(cli, {})
    return [line for name, (ok, line) in results.items()
            if not ok and (name in REQUIRED or name not in limits)]


def test_sabotage_the_ledger_consumer_disabled_is_caught(rig, capsys):
    """(1) Consumer dead — the configuration this corpus ran in until 2026-08-04.

    With user identity coming from the screen alone, opencode's ordinal reconciliation
    over-counts: seven user turns for six sends. That this was invisible for the whole life of
    the corpus is the reason the consumer had to be wired in.
    """
    results = _replay_checks(rig, _SABOTAGE_CLI, every=1, phase=0, capsys=capsys,
                             no_consumer=True)
    assert _required_failures(results, _SABOTAGE_CLI), (
        "the harness stayed GREEN with the ledger consumer dead — it is not testing the "
        "consumer at all")
    # The liveness check is not even EMITTED when the consumer is off, which is its own
    # signal: a REQUIRED check that is absent must never read as a pass.
    assert "the ledger consumer ran and recorded turns" not in results
    assert not results["every step is a user turn, in order"][0], \
        "opencode over-counts user turns from the screen alone (7 for 6 sends)"


def test_sabotage_ledger_events_derived_from_screens_is_caught(rig, capsys, monkeypatch):
    """(2) Ledger events re-derived from the SCREENS instead of the manifest steps.

    The failure mode this guards is subtle and fatal: a ledger built by scraping the frames
    would agree with the screen parser by construction, so every check would pass and prove
    nothing. Modelled by feeding the ledger what the SCREEN shows (the first non-blank row of
    each frame) instead of what the manifest says was submitted.
    """
    real_submit = rig.CorpusLedger.submit_terminal
    seen_screens: list = []

    def from_screen(self, text):
        # Whatever is on screen at this moment, not what the operator typed.
        real_submit(self, (seen_screens[-1] if seen_screens else text)[:60] or text)

    monkeypatch.setattr(rig.CorpusLedger, "submit_terminal", from_screen)
    real_replay_load = rig._load

    def load(corpus, cli):
        manifest, screens = real_replay_load(corpus, cli)
        seen_screens.clear()
        seen_screens.extend(next((ln for ln in s.splitlines() if ln.strip()), "") for s in screens)
        return manifest, screens

    monkeypatch.setattr(rig, "_load", load)
    results = _replay_checks(rig, _SABOTAGE_CLI, every=1, phase=0, capsys=capsys)
    assert _required_failures(results, _SABOTAGE_CLI), (
        "a SCREEN-derived ledger passed every check — the harness would be agreeing with "
        "itself and could never catch a parser that mis-reads what was submitted")


def test_sabotage_an_identical_submission_collapsed_into_one_turn_is_caught(rig, capsys,
                                                                           monkeypatch):
    """(3) The repeated 'hi' collapsed to one turn — the defect the ledger exists to prevent."""
    # Sabotage at the COMMIT, so it catches the repeat whichever door it came through: the
    # two "hi"s arrive by different routes (send box, then terminal) and a text-keyed dedupe
    # anywhere in the chain collapses them. That belief — "we already have this message" — is
    # the exact one the contract forbids and `input_seq` exists to replace.
    real_input = rig.CorpusLedger.input
    sent: set = set()

    def dedupe(self, sid, data, source=None, atomic=False):
        out = real_input(self, sid, data, source=source, atomic=atomic)
        kept = []
        for event in out.get("input_events") or []:
            text = (event.get("text") or "").strip()
            if text and text in sent:
                continue                 # the wrong belief, applied
            if text:
                sent.add(text)
            kept.append(event)
        out["input_events"] = kept
        self._led._events = [e for e in self._led._events
                             if (e.get("text") or "").strip() not in sent
                             or e in kept or (e.get("text") or "").strip() == ""]
        return out

    monkeypatch.setattr(rig.CorpusLedger, "input", dedupe)
    results = _replay_checks(rig, _SABOTAGE_CLI, every=1, phase=0, capsys=capsys)
    assert not results["the repeated 'hi' is TWO turns, one per door"][0], \
        "the identical repeat still read as two turns after one of them was suppressed"


def test_sabotage_a_duplicated_assistant_prefix_is_caught(rig, capsys, monkeypatch):
    """(4) Growing-prefix duplicates — a streamed reply stored as many turns.

    THE SABOTAGE MOVED, 2026-08-09, because the defect it simulated was FIXED. It disabled
    `_drop_swallowed_prompt`, which left the operator's prompt glued to opencode's reply and
    produced a prefix pair for the check to catch. That pair's root cause was the same
    window-derived `pos` as kimi's retired PRODUCTION_CADENCE_OPEN entry — opencode's store
    delegates to codex's position-anchored write_turn — so with the store-ahead-of-screen
    alignment fixed, the trim-disabled replay stores one section per reply and there is
    nothing left to catch (measured: 1 pair before the fix, 0 after).

    The sabotage now disables the position anchor DIRECTLY: `turn_pos` withheld on every
    append, so kimi's replace-on-grow can never fire and each growth stage of a streamed
    reply appends. Measured 2026-08-09: 37 pairs. If the check stays green with the anchor
    off, the harness is not watching the class it names.
    """
    import chat_history.store as store
    real_append = store.append_assistant_message

    def no_anchor(pane, text, *, now=None, source=None, turn_pos=None):
        return real_append(pane, text, now=now, source=source, turn_pos=None)

    monkeypatch.setattr(store, "append_assistant_message", no_anchor)
    results = _replay_checks(rig, "kimi", every=1, phase=0, capsys=capsys)
    assert not results["no growing-prefix assistant duplicates"][0], (
        "with turn_pos withheld, kimi's replace-on-grow never fires and its streamed replies "
        "append at every growth stage — and the harness did not notice")


def test_sabotage_tool_or_code_material_leaking_into_conversation_is_caught(rig, capsys,
                                                                           monkeypatch):
    """(5) Stream ownership — a tool row reaching the conversation must be caught.

    The injected rows are deliberately the shapes the REPLACED detector could not see. Its four
    patterns were all anchored at line start, and `[tool:`/`[result:` never appear in any CLI's
    output at all — they are what the store would echo, not what a CLI paints. So a sabotage
    built from `[tool: …]` proved only that the canary could catch a shape nothing produces,
    which is how it kept passing while 90 real rows sat in the fleet's conversations. These
    three are lifted from the corpus: a FOLDED qwen tool row (the pane's right-edge scrollbar
    glued in front of it by paragraph joining, so the line begins with prose), a hermes diff
    body row, and a claude result gutter.
    """
    import chat_history.chain as chain
    import chat_history.store as store
    real_sync = store.sync_messages

    def leaky(pane, lines, **kw):
        lines = list(lines) + [
            "</think>" + " " * 40 + "█✓ Shell sed -i 's/range(3)/range(5)/' snake_zq.py",
            "+    direction = (1, 0)",
            "  ⎿ \xa0Wrote 59 lines to snake_zq.py",
        ]
        return real_sync(pane, lines, **kw)

    monkeypatch.setattr(store, "sync_messages", leaky)
    # THE SABOTAGE NOW HAS TO DEFEAT THE PRODUCT, not just the parser, and that is a change in
    # the world rather than in this test's ambition. Injecting these rows used to reach the
    # conversation because nothing routed them anywhere; the chain-integrity stage now takes
    # them out at the store's write seam, so the same injection alone leaves the canary GREEN.
    # Disarming the router is therefore part of the sabotage — and doing it this way grades BOTH
    # mechanisms in one run: the router is what stops the leak, and the canary is what would see
    # it if the router ever stopped.
    passthrough = lambda text: chain.Routed(conversation=str(text or ""), spans=(), counts={})
    monkeypatch.setattr(chain, "route_output", passthrough)
    monkeypatch.setattr(store.chain, "route_output", passthrough)
    results = _replay_checks(rig, _SABOTAGE_CLI, every=1, phase=0, capsys=capsys)
    assert not results["the conversation carries no tool/code ROWS"][0], \
        "a tool row and a numbered diff row landed in the conversation unnoticed"


def test_sabotage_the_chain_integrity_router_disabled_is_caught(rig, capsys, monkeypatch):
    """(9) THE CLEAN SPLIT ITSELF — the ninth counterfactual, and the one this card's section 4
    is about.

    The check above proves the canary can SEE a leak. This one proves the product is what
    PREVENTS it: no rows are injected at all, the corpus is replayed exactly as it ships, and the
    only change is that ``chain.route_output`` becomes a passthrough. If the fleet still comes
    back clean then the three CLIs that leaked 34 / 30 / 7 code rows are clean for some reason
    other than the routing stage, and deleting their ``STREAM_OWNERSHIP_OPEN`` entries was
    unearned.
    """
    import chat_history.chain as chain
    import chat_history.store as store
    passthrough = lambda text: chain.Routed(conversation=str(text or ""), spans=(), counts={})
    monkeypatch.setattr(chain, "route_output", passthrough)
    monkeypatch.setattr(store.chain, "route_output", passthrough)
    results = _replay_checks(rig, "qwen", every=1, phase=0, capsys=capsys)
    ok, line = results["the conversation carries no tool/code ROWS"]
    assert not ok, (
        "with the chain-integrity router disabled the corpus is STILL clean — so the routing "
        "stage is not what fixed the leak, and the deleted STREAM_OWNERSHIP_OPEN entries were "
        "removed on the strength of something else")
    assert "34 row(s)" in line, (
        f"the router-off leak is no longer the measured 34 rows: {line!r}. Re-measure before "
        f"trusting either number — the fix and the defect have to describe the same thing")


def test_sabotage_a_turn_relabelled_to_the_wrong_door_is_caught(rig, capsys, monkeypatch):
    """(6) Provenance — a turn stamped with a door it did not come through.

    The gate this closes was open for the whole life of the corpus: the check asserted
    ``users[0]["source"] == observatory_sendbox`` and the send-box step IS turn one, so the
    other five doors were never looked at. Relabelling them changed nothing.

    THE SABOTAGE HAS TO HIT BOTH SEAMS, and that is the part worth writing down. An audit
    attempt at this patched ``store.sync_messages`` only, saw the gate stay green, and read
    that as the check being blind — but the direct-terminal turns in this corpus are written
    by the LEDGER CONSUMER through ``store.append_user_message``, so nothing was relabelled at
    all and the run proved nothing either way. Two lanes write user turns; a provenance
    sabotage that covers one of them is not a sabotage.
    """
    import chat_history.store as store
    from chat_history import ingress

    real_sync, real_append = store.sync_messages, store.append_user_message

    def relabel_sync(pane, lines, **kw):
        if kw.get("source") == ingress.DIRECT:
            kw["source"] = ingress.SENDBOX
        return real_sync(pane, lines, **kw)

    def relabel_append(pane, text, **kw):
        if kw.get("source") == ingress.DIRECT:
            kw["source"] = ingress.SENDBOX
        return real_append(pane, text, **kw)

    monkeypatch.setattr(store, "sync_messages", relabel_sync)
    monkeypatch.setattr(store, "append_user_message", relabel_append)
    results = _replay_checks(rig, _SABOTAGE_CLI, every=1, phase=0, capsys=capsys)
    assert not results["every step carries the provenance of the door it came through"][0], (
        "every direct-terminal turn was stamped observatory_sendbox and the harness called it "
        "clean — the provenance check is looking at turn one only again")


def test_sabotage_production_arming_replaced_with_force_arming_is_caught(rig, capsys):
    """(7) Force-arming is not production. claude ships DISARMED for the screen door because
    its own corpus caught that door fabricating turns; a gate that force-arms would grade a
    configuration nobody runs, and would let that fabrication read as a known limit."""
    results = _replay_checks(rig, "claude", every=4, phase=2, capsys=capsys, force_arm=True)
    assert _required_failures(results, "claude"), (
        "force-arming claude's own corpus at production cadence produced a CLEAN result — the "
        "reason claude ships disarmed no longer reproduces, and the arming list needs "
        "re-deciding on evidence rather than left as-is")


# --- the ring capture's SHAPE ----------------------------------------------------------
#
# An audit measured the ring artifacts of the 2026-08-06 sweep and found opencode's at 342,727
# bytes across six files with ZERO newlines — one line per capture. Six of seven CLIs are
# line-structured; opencode is not, and nothing noticed, because every gate in the rig grades the
# SCREENS. It cleared readiness, the tool-row floor, the per-step ring evidence and the late-span
# check while writing a ring no line-based reader can use.
#
# THE MEASUREMENT, verbatim, at the 122-column production geometry. `max_line` is what separates
# them and it is not close: six between 1.0x and 7.6x the pane width, one at 1,344x.
RING_SHAPES_2026_08_06 = [
    # cli,          bytes,   lines,  max_line, structured
    ("claude",       99485,  12993,      122,  True),
    ("qwen",       3354763,  51590,      122,  True),
    ("antigravity",  18814,    396,      121,  True),
    ("kimi",         40224,   1056,      125,  True),
    ("hermes",      493165,  20508,      740,  True),
    ("codex",        37640,    614,      925,  True),
    ("opencode",    306857,      6,   163969,  False),
]


@pytest.mark.parametrize("cli,nbytes,lines,max_line,structured",
                         RING_SHAPES_2026_08_06,
                         ids=[r[0] for r in RING_SHAPES_2026_08_06])
def test_the_ring_shape_verdict_matches_what_the_seven_captures_measured(
        cli, nbytes, lines, max_line, structured):
    rig = _rig()
    shape = {"bytes": nbytes, "lines": lines, "max_line": max_line}
    why = rig._unstructured_ring_reason(shape, 122)
    assert (not why) is structured, f"{cli}: verdict flipped — {why or 'now called structured'}"
    if not structured:
        assert "163969" in why and "122 columns" in why, (
            "the reason must carry the numbers, or nobody can check it: " + why)


def test_a_ring_with_no_newline_at_all_is_named_as_such():
    """opencode's actual shape. The stripper preserves \\t, \\n and \\r, so a stripped capture
    with no newline is a stream that never had one — which is why this is a capture check and not
    a stripper bug."""
    rig = _rig()
    why = rig._unstructured_ring_reason({"bytes": 342727, "lines": 1, "max_line": 342727}, 122)
    assert "ONE line" in why and "no newline" in why, why


def test_the_bar_sits_between_the_worst_real_capture_and_the_failure():
    """A threshold nobody can fail is not a threshold, and one that fails real data is worse.
    codex's 925 is the longest legitimate line any of the seven produced; the bar must clear it
    and must still be reachable."""
    rig = _rig()
    bar = rig._RING_LINE_SLACK * 122
    assert 925 < bar < 163969, f"bar {bar} does not separate the measurement"
    assert not rig._unstructured_ring_reason({"bytes": 40000, "lines": 40, "max_line": bar}, 122)
    assert rig._unstructured_ring_reason({"bytes": 40000, "lines": 40, "max_line": bar + 1}, 122)


def test_an_empty_ring_is_a_different_complaint():
    """A capture that produced nothing is caught by the journey floor with its own message. This
    check must not claim it as well, or two defects arrive wearing one name.

    THE SECOND CASE IS THE ONE THAT MATTERS, and a revert had to find it: when every ring capture
    raised, `_merged_ring_shape` returns {} — no "bytes" key at all. The first branch INDEXES
    shape["bytes"], so without the guard the check raises KeyError on the run it is supposed to
    describe. The first assertion below passes with the guard deleted; only this one fails."""
    rig = _rig()
    assert rig._unstructured_ring_reason({"bytes": 0, "lines": 1, "max_line": 0}, 122) == ""
    assert rig._unstructured_ring_reason({}, 122) == "", (
        "a run with no ring captures at all must be reported by the journey floor, not crash here")
    assert rig._merged_ring_shape([]) == {}
    assert rig._merged_ring_shape([{"key": "a"}, {"key": "b"}]) == {}


def test_one_bad_step_is_not_averaged_away_by_five_good_ones():
    """THE STATISTIC MATTERS. Summing bytes and lines and dividing would let a single
    newline-less step hide behind healthy neighbours — an average answers "typically", and the
    question is "did this ever happen"."""
    rig = _rig()
    steps = [{"ring": {"bytes": 9000, "lines": 300, "max_line": 122}} for _ in range(5)]
    steps.append({"ring": {"bytes": 163969, "lines": 1, "max_line": 163969}})
    merged = rig._merged_ring_shape(steps)
    assert merged["max_line"] == 163969, "the worst step was averaged out of existence"
    assert rig._unstructured_ring_reason(merged, 122)


def test_the_shape_is_measured_against_the_geometry_the_run_actually_used():
    rig = _rig()
    assert rig._cols_of({"geometry": "122x43"}) == 122
    assert rig._cols_of({"geometry": ""}) == 0
    assert rig._cols_of({}) == 0
    # ... and an unknown width must not make the check silently permissive: the fallback is a
    # narrow 80, so the bar goes DOWN, not up.
    assert rig._unstructured_ring_reason({"bytes": 9000, "lines": 2, "max_line": 1400}, 0)


def test_the_ring_shape_is_recorded_for_every_step_and_summarised_for_the_run():
    """A measurement nothing writes down is a measurement nobody can act on. Two open items want
    this data — the deferred production-scrollback counts and card 8a's committed fixture — and
    both would have been built on 342 KB of one line."""
    src = _RIG.read_text(encoding="utf-8")
    assert '"ring": ring_shape' in src, "the per-step shape is not written to the manifest"
    assert 'manifest["ring_structured"]' in src and 'manifest["ring_note"]' in src, (
        "the run-level verdict is not written to the manifest")
    assert '"ring_structured": manifest.get("ring_structured")' in src, (
        "shape.json does not carry the verdict, so a replay cannot see it")


# --- the growing-prefix formula, widened past neighbours --------------------------------
#
# The rig compared `asst[i]` with `asst[i-1]` only. That narrowness was a NAMED blocker on the
# qwen live finding — "a non-adjacent growing-prefix pair is invisible to it however deep the
# capture goes" — and the live measurement made it concrete: adjacent pairs were 2 on every one
# of five runs while all-pairs ran 2 to 4, so on three of the five the neighbours-only formula
# saw two thirds of the defect at best.
#
# THE MEASURED POPULATION, over eight corpora x four phases x two cadences plus the sabotage
# replay. It is what both halves of the rule were read off, and the margin is narrow enough that
# guessing would have got it wrong — twice, in the two different directions.
GROWING_PREFIX_POPULATION = [
    # shared prefix, adjacent?, genuine?, what it is
    (2, False, False, 'claude section 15 is the literal text "13" — an unrelated later section '
                      "happens to start with it"),
    (8, True, True, '"Deleted." — the sabotage replay\'s own injected duplicate, and the guard '
                    "that exists to catch this check going blind"),
    (42, True, True, "kimi assistant[4]/[5], 42 -> 148"),
    (150, True, True, "kimi assistant[2]/[3], 150 -> 429"),
]


@pytest.mark.parametrize("n,adjacent,genuine,what", GROWING_PREFIX_POPULATION,
                         ids=[f"{r[0]}ch" for r in GROWING_PREFIX_POPULATION])
def test_the_formula_agrees_with_every_pair_the_corpora_actually_contain(n, adjacent, genuine,
                                                                         what):
    rig = _rig()
    head = ("x" * n) if n > 1 else "1"
    head = head[:n] or "x"
    texts = [head, head + " and then a great deal more text than the prefix"] if adjacent else \
            [head, "an unrelated section", "another one", head + " plus more text entirely"]
    found = rig._growing_prefix_pairs(texts)
    assert bool(found) is genuine, f"{what}: {'missed' if genuine else 'false positive'}"


def test_a_short_NON_adjacent_match_is_a_coincidence_and_is_not_reported():
    """THE FALSE ALARM THIS ALMOST SHIPPED. Widening to all pairs fired immediately on claude,
    and the hit was `"13"` prefixing an unrelated section four places later. A check that cries
    wolf on a committed corpus is worse than the blind spot it replaced — the blind spot at least
    does not get anybody to weaken something."""
    rig = _rig()
    assert rig._growing_prefix_pairs(["13", "a", "b", "13\n\nList /tmp/x && rm -rf y"]) == []


def test_a_LONG_non_adjacent_growth_is_reported_which_is_the_whole_point():
    rig = _rig()
    real = "Create a small snake game in Python, using curses, and then run it to check"
    pairs = rig._growing_prefix_pairs([real, "a tool row landed here", real + " — and here it is"])
    assert pairs == [(0, 2)], f"the non-adjacent growth was not seen: {pairs}"


def test_neighbours_carry_NO_length_bar_so_nothing_the_old_formula_caught_is_lost():
    """The first version of this applied one flat minimum to every pair. It had to sit between
    the 2-character coincidence and the 8-character genuine one — a two-character margin — and at
    24 it silently disarmed the sabotage guard. Adjacency is evidence in its own right; the bar
    exists only for the reach that was added."""
    rig = _rig()
    assert rig._growing_prefix_pairs(["Deleted.", "Deleted. Removed /tmp/x and listed the dir"]) \
        == [(0, 1)]


def test_BOTH_signals_are_reachable_in_both_directions():
    """A threshold nothing can cross either way is decoration, and there are two of them.

    They are an OR, not an AND, and each closes the other's blind spot: the ratio would miss an
    early tear of a very long reply, and the absolute length would miss a short probe-token
    growth — which is exactly what the committed qwen evidence is made of."""
    rig = _rig()
    ratio, length = rig._MIN_NON_ADJACENT_RATIO, rig._MIN_NON_ADJACENT_PREFIX

    # THE RATIO PATH: short prefix, substantial share of the later section.
    head = "x" * 10
    big = head + "y" * int(10 / ratio - 10) 
    assert rig._growing_prefix_pairs([head, "gap", big]) == [(0, 2)], "at the ratio bar"
    assert rig._growing_prefix_pairs([head, "gap", big + "y" * 40]) == [], "under it"

    # THE LENGTH PATH: ratio far below the bar, absolute prefix long enough on its own.
    long_head = "z" * length
    huge = long_head + "w" * (length * 100)
    assert len(long_head) < ratio * len(huge), "the ratio must NOT be what carries this case"
    assert rig._growing_prefix_pairs([long_head, "gap", huge]) == [(0, 2)]
    short_head = "z" * (length - 1)
    assert rig._growing_prefix_pairs(
        [short_head, "gap", short_head + "w" * (length * 100)]) == [], "one char under, both fail"


def test_two_IDENTICAL_sections_are_the_other_checks_business_not_this_one():
    """A growth is STRICTLY longer. Two identical sections satisfy `startswith` and are a verbatim
    repeat — which has its own check and its own message one line below in the rig. Without the
    length clause both checks fail on the same data and two defects arrive wearing one name, the
    same conflation the ring-shape check had to avoid with empty captures.

    A revert found this untested: relaxing the clause failed nothing, because nothing here had
    ever handed the function two equal strings."""
    rig = _rig()
    same = "an assistant section long enough to clear every bar in this file"
    assert rig._growing_prefix_pairs([same, same]) == []
    assert rig._growing_prefix_pairs([same, "gap", same]) == []
    assert rig._growing_prefix_pairs([same, same + "!"]) == [(0, 1)]


def test_a_retired_blocker_leaves_a_record_and_appears_in_no_live_entry():
    """A blocker that is simply deleted leaves no trace it was ever true, and a shorter list
    reads the same whether the thing was fixed or quietly dropped. An audit already walked
    through that hole once — removing a NAME from the expectation made 32 tests pass."""
    assert LIVE_ONLY_BLOCKERS_RETIRED, (
        "the retirement record is empty — emptying it is the one-line way to make every check "
        "below vacuous, which is how the last three anti-deletion guards were needed")
    for name, (when, changed, worth) in sorted(LIVE_ONLY_BLOCKERS_RETIRED.items()):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", when), f"{name}: {when!r} is not a date"
        assert len(changed) > 60 and len(worth) > 60, (
            f"{name}: a retirement without what changed and what it is worth is a deletion with "
            f"a timestamp")
        assert name not in LIVE_ONLY_BLOCKERS, f"{name} is retired and still listed as holding"
        assert name not in _BLOCKER_NEEDLES, f"{name} is retired and still has a needle"
        for key, entry in LIVE_ONLY_OPEN.items():
            assert name not in entry["blocked_offline_by"], f"{key} still blocked by {name}"
        for key, expected in LIVE_ONLY_EXPECTED_BLOCKERS.items():
            assert name not in expected, f"{key} still expects {name}"


def test_the_qwen_record_is_still_blocked_by_something_or_it_should_not_be_live_only():
    """Retiring one of two blockers must not leave a live-only record with no reason to be one.
    If the last blocker ever goes, the entry belongs in PRODUCTION_CADENCE_OPEN and the structure
    says so — this is the check that makes anybody notice."""
    for key, entry in LIVE_ONLY_OPEN.items():
        assert entry["blocked_offline_by"], (
            f"{key}: no blockers left. An offline gate can see it now, so move it to "
            f"PRODUCTION_CADENCE_OPEN where the staleness rules apply.")


#: The NON-ADJACENT pairs the committed qwen evidence actually contains, verbatim. These are what
#: the record's `non_adjacent_range` is made of, and a bar of 24 characters excluded every one of
#: them while every assertion about the record stayed green — because the fixture was graded by a
#: private copy of the rule rather than by the rig.
QWEN_EVIDENCE_NON_ADJACENT = [
    ("︎ REPEAT_qwen_4417", "︎ REPEAT_qwen_4417\nPASTE_TWO_4417 ​"),
    ("︎ PC7781XX", "︎ PC7781XX\nand now also say BETA4417 ​"),
]


@pytest.mark.parametrize("early,later", QWEN_EVIDENCE_NON_ADJACENT,
                         ids=["REPEAT_18ch", "PC7781XX_10ch"])
def test_the_formula_keeps_the_pairs_the_committed_evidence_was_packed_to_show(early, later):
    """THE DEFECT, executed on the real strings. Both are a partial and its completion two
    sections apart — the journey's own probe tokens — and both are SHORT, which is the opposite
    of what the first bar assumed about live data. An assumption about a fixture that is committed
    in this repo is a measurement nobody took."""
    rig = _rig()
    assert rig._growing_prefix_pairs([early, "an unrelated section in between", later]) == [(0, 2)]


def test_the_evidence_grader_calls_the_rig_rather_than_reimplementing_it():
    """THE STRUCTURAL HALF, and it is the half that let the value be wrong for a whole pass. The
    helper that grades the fixture used to carry its own copy of the startswith test under a
    docstring saying it was "the SAME test the rig uses". When the rig's formula changed, the copy
    did not, so the record and the code could not contradict each other in any test.

    Asserted by BEHAVIOUR, not by reading the source: monkeypatching the rig's function must
    change what the grader reports. A source check would pass on a helper that imported the rig
    and then ignored it."""
    sections = [{"role": "assistant", "text": t} for t in ("aaaaaaaaaaaa", "aaaaaaaaaaaabbbb")]
    assert _growing_prefix_counts(sections) == (1, 1), "the real rig does not see the real pair"

    class _Stub:
        calls = []

        @staticmethod
        def _growing_prefix_pairs(texts, **kw):
            _Stub.calls.append(list(texts))
            return []

    assert _growing_prefix_counts(sections, rig=_Stub) == (0, 0), (
        "the grader still reports pairs with the formula stubbed out — it is not the rig's rule "
        "being applied to the committed evidence")
    assert _Stub.calls == [["aaaaaaaaaaaa", "aaaaaaaaaaaabbbb"]], (
        "the assistant sections did not reach the formula at all")


def test_the_recorded_ranges_come_out_of_the_rig_on_the_committed_chats():
    """The record and the code, on the same five chats, through one rule. This is the assertion
    whose absence the audit found: `all_pairs_range` and `non_adjacent_range` were checkable
    against a local copy of the old formula and against nothing else."""
    rig = _rig()
    entry = LIVE_ONLY_OPEN[("qwen", "no growing-prefix assistant duplicates")]
    per_chat = []
    for chat in _evidence()["chats"]:
        asst = [s["text"] for s in chat["sections"] if s["role"] == "assistant" and s["text"]]
        pairs = rig._growing_prefix_pairs(asst)
        adj = sum(1 for i, j in pairs if j == i + 1)
        per_chat.append((adj, len(pairs), len(pairs) - adj))
    assert {a for a, _, _ in per_chat} == {entry["adjacent_pairs"]}
    assert (min(p for _, p, _ in per_chat), max(p for _, p, _ in per_chat)) \
        == entry["all_pairs_range"], "the SHIPPED formula does not reproduce all_pairs_range"
    assert (min(n for _, _, n in per_chat), max(n for _, _, n in per_chat)) \
        == entry["non_adjacent_range"], (
            "the SHIPPED formula does not reproduce non_adjacent_range — a bar that excludes the "
            "evidence's own pairs is how this was found")


# --- the scrollback wiring's cost, and whether the record of it is still true ------------

def test_the_scrollback_cost_record_is_dated_complete_and_about_real_clis():
    """A cost estimate nothing re-derives decays like every other unexecuted claim. This one had
    already: three of five rows wrong in two days, and one failure attributed to a change that
    does not cause it."""
    rec = SCROLLBACK_WIRING_COST
    for field in ("measured", "was_measured"):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec[field]), f"{field}: not an absolute date"
    assert rec["measured"] > rec["was_measured"], "the re-measurement is older than what it replaces"
    corpora = set(_corpora())
    named = set(rec["delta"]) | set(rec["unchanged"]) | set(rec["baseline_not_caused_by_wiring"])
    assert named <= corpora, f"the record names CLIs with no corpus: {sorted(named - corpora)}"
    assert set(rec["delta"]) | set(rec["unchanged"]) == corpora, (
        f"every corpus must be either affected or explicitly unchanged — missing "
        f"{sorted(corpora - (set(rec['delta']) | set(rec['unchanged'])))}. 'Four CLIs are "
        f"affected' and 'these four are not' are different claims and only the second is "
        f"falsifiable")
    assert not (set(rec["delta"]) & set(rec["unchanged"])), "a CLI is both affected and unchanged"
    for cli, lines in rec["delta"].items():
        assert lines, f"{cli}: listed as affected with nothing measured"
        for line in lines:
            name = line.split(" — ")[0]
            assert "—" in line or name in _CHECKS_WITH_NO_DETAIL, (
                f"{cli}: {line!r} carries no measurement, only a check name")


#: Checks the rig emits as a bare pass/fail, with no number to record. Kept as an explicit LIST
#: rather than relaxing the assertion above, because "this one has no detail" and "somebody wrote
#: down a check name and no measurement" look identical otherwise. Each is verified below to be
#: detail-less in the rig itself, so the exemption cannot outlive the fact.
_CHECKS_WITH_NO_DETAIL = frozenset({
    "the snake file reached the code_history store",
})


def test_the_detail_less_exemption_matches_what_the_rig_actually_emits():
    """An exemption list that nothing checks becomes a place to hide. Each name here must really
    be a two-argument `f.add` in the rig — a check that grew a detail must lose its exemption."""
    src = _RIG.read_text(encoding="utf-8")
    for name in _CHECKS_WITH_NO_DETAIL:
        call = re.search(r'f\.add\("' + re.escape(name) + r'",(.*?)\)\n', src, re.DOTALL)
        assert call, f"{name!r} is not a check this rig emits at all"
        assert call.group(1).count(",") == 0, (
            f"{name!r} now carries a detail argument — record its measurement instead of "
            f"exempting it")


def _rig_check_names() -> set:
    """Every check name the rig emits, read out of its `f.add(` calls."""
    return set(re.findall(r'f\.add\(\s*"([^"]+)"', _RIG.read_text(encoding="utf-8")))


def test_every_check_the_wiring_would_break_is_a_real_check_name():
    """A record naming a check that does not exist grades nothing.

    THE FIRST VERSION OF THIS TEST GRADED NOTHING EITHER, and an audit executed it: it compared
    the record against `set(REQUIRED)` plus a hand-written literal of three strings, carried a
    dead `io.StringIO()` and a `with redirect_stdout(buf): pass`, and used the rig only for
    `assert rig is not None`. Renaming every check in the rig left it green — a test that passes
    with the thing it measures emitting nothing at all. The exemption test three lines below was
    written correctly in the same commit, which is the part worth remembering: the right shape
    was already on the screen.
    """
    names = _rig_check_names()
    assert len(names) > 10, f"the rig's check names did not parse — got {sorted(names)}"
    for cli, lines in SCROLLBACK_WIRING_COST["delta"].items():
        for line in lines:
            name = line.split(" — ")[0]
            assert name in names, f"{cli}: {name!r} is not a check this rig emits"
    for cli, lines in SCROLLBACK_WIRING_COST["baseline_not_caused_by_wiring"].items():
        for name in lines:
            assert name in names, f"{cli} baseline: {name!r} is not a check this rig emits"


def test_the_required_checks_are_names_the_rig_actually_emits():
    """The same reading, applied to REQUIRED itself. A non-waivable list naming a check nobody
    emits is a guarantee about nothing, and it is what let the record's names go unchecked: they
    were compared against REQUIRED, and REQUIRED was compared against nothing."""
    names = _rig_check_names()
    missing = [c for c in REQUIRED if c not in names]
    assert not missing, f"REQUIRED names checks the rig does not emit: {missing}"


def test_the_wiring_would_break_checks_that_CANNOT_be_waived_which_is_why_it_is_not_wired():
    """The reason this stays blind, executed. If every newly-failing check were waivable, the
    honest move would be to wire it and record the waivers — so the claim "each needs its own
    diagnosis first" has to be true, not asserted."""
    lines = [line for lines_ in SCROLLBACK_WIRING_COST["delta"].values() for line in lines_]
    assert lines, "the record claims the wiring breaks nothing"
    waivable = [line for line in lines if line.split(" — ")[0] not in REQUIRED]
    # ALL, not ANY. The first version asserted only that the list was non-empty, which would hold
    # with one line in five non-waivable — and at the time it WAS 5 of 6, the sixth being
    # antigravity's code_history, which could have gone straight into KNOWN_LIMITS. An audit
    # pointed at the gap; the corrected measurement removed that line for an unrelated reason,
    # which is exactly when a weak assertion stops being noticed.
    assert not waivable, (
        f"{waivable} could go in KNOWN_LIMITS with a reason — the claim 'each needs its own "
        f"diagnosis first' does not cover them, so either record them as waivers or stop using "
        f"that as the reason the stub stays blind")


def test_the_blind_stub_is_still_the_thing_the_record_is_about():
    """The record describes a cost that only exists while the stub is blind. If somebody wires it,
    this fails and asks for the record to be retired rather than left describing history."""
    name = "rig_capture_stub_is_scrollback_blind"
    assert name in LIVE_ONLY_BLOCKERS, f"{name} was retired — SCROLLBACK_WIRING_COST is now history"
    meaning, holds = LIVE_ONLY_BLOCKERS[name]
    code, _prose = _rig_code_and_prose()
    assert holds(code), (
        "the capture stub honours scrollback now, so the recorded cost has been PAID — move the "
        "measurements into the per-CLI records they became and retire this one")


def test_the_payoff_names_the_record_the_wiring_would_unblock():
    """A cost with no recorded benefit gets deferred forever by whoever reads it next."""
    payoff = SCROLLBACK_WIRING_COST["payoff"]
    assert "hypothesis" in payoff, "the payoff does not say what changes about the qwen record"
    entry = LIVE_ONLY_OPEN[("qwen", "no growing-prefix assistant duplicates")]
    assert entry["cause_status"] == "hypothesis", (
        "qwen's cause is no longer a hypothesis, so the payoff sentence is stale")
    assert "rig_capture_stub_is_scrollback_blind" in entry["blocked_offline_by"]


def _pair_counts_in(detail: str):
    """``(total, adjacent, non_adjacent)`` out of a growing-prefix detail line, or None.

    The rig writes ``17 (5 adjacent, 12 non-adjacent): asst[2]/[3] 121->150, ...``; the record
    carries the same head. Parsing both through one function is what lets them be compared —
    the previous comparison split on the em dash and threw the numbers away.
    """
    import re as _re

    m = _re.match(r"\s*(\d+)\s*\((\d+) adjacent, (\d+) non-adjacent\)", str(detail))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def _wiring_delta(rig, cli, capsys) -> dict:
    """The checks wiring the scrollback would newly break for `cli`, name -> the rig's own line.

    The record's own method, executed: replay once with the shipped blind model and once with the
    scrollback-honouring one, and difference. The difference is what makes a standing waiver stay
    a waiver rather than becoming something the wiring caused.
    """
    real = rig._capture_model
    try:
        blind = {k for k, (ok, _line) in _replay_checks(
            rig, cli, every=1, phase=0, capsys=capsys).items() if not ok}
        rig._capture_model = rig._scrollback_capture_model
        wired_all = _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
        wired = {k for k, (ok, _line) in wired_all.items() if not ok}
    finally:
        rig._capture_model = real
    return {k: wired_all[k][1] for k in wired - blind}


def test_the_recorded_wiring_cost_is_RE_DERIVED_not_just_read(rig, capsys):
    """THE ONE UNEXECUTED CLAIM IN THIS FILE, and it had been wrong twice in three days.

    Six tests grade this record's SHAPE — dated, complete over the corpora, real check names, all
    non-waivable, blocker still holds, payoff consistent — and none of them graded a NUMBER. Both
    corrections came from outside the suite: 2026-08-04's estimate claimed tool_calls and
    code_history for qwen (neither is the wiring's), and 2026-08-06's claimed two pairs including
    an `asst[5]/[6] 1->756` that does not exist. qwen alone re-derives in about five seconds and
    would have caught both.

    WHAT IS AND IS NOT RE-DERIVED, named in one place so a bounded coverage cannot read as a
    complete one. qwen and kimi are: qwen is the cheapest and the one the record's PAYOFF is
    about, kimi is the row the capped model overstated six-fold (102 -> 17) and the one
    ``constraints`` spends a paragraph on. antigravity is, by its own test below — it is the row
    that was wrong. hermes is NOT: it is the slowest of them by an order of magnitude
    (`WIRING_REPLAY_SECONDS` carries the figures, in ONE place, because two records restating
    them by hand disagreed by 2x) and its row is the only one unchanged across both measurements
    — the most cost for the answer least likely to move.

    An earlier version of this rationale named hermes and left kimi silent, which is the same
    omission wearing a smaller number: a coverage that does not say what it dropped reads as
    covering it.
    """
    # DRIVEN BY THE RECORD, so the claim and the measurement cannot drift: adding a name to
    # `re_derived_by_the_suite` measures it here, removing one stops measuring it, and there is
    # no second list to keep in step. (antigravity is in that tuple too and has its own test
    # below, because "unchanged" is asserted differently from "these checks broke".)
    todo = [c for c in SCROLLBACK_WIRING_COST["re_derived_by_the_suite"] if c != "antigravity"]
    assert todo, "the record claims no row is re-derived"
    for cli in todo:
        rows = SCROLLBACK_WIRING_COST["delta"].get(cli)
        assert rows is not None, (
            f"{cli} is listed as re-derived and has no row in `delta`. If it belongs in "
            f"`unchanged`, it needs the antigravity-shaped test — an empty delta is asserted "
            f"differently from a set of broken checks")
        produced = _wiring_delta(rig, cli, capsys)
        assert set(produced) == {line.split(" — ")[0] for line in rows}, (
            f"the recorded {cli} row is not what the corpus produces. Re-measure both arms and "
            f"rewrite the row — do not reconcile it")
        # AND THE NUMBERS IN IT. The comparison used to split on the em dash and throw the detail
        # away, so "17 (5 adjacent, 12 non-adjacent)" — the figure two audits and four commits
        # were spent correcting — was free text: editing it to 99 (40, 59) left the suite green.
        for line in rows:
            name, _, detail = line.partition(" — ")
            want, got = _pair_counts_in(detail), _pair_counts_in(produced[name].partition(" — ")[2])
            if want is None and got is None:
                continue
            assert want == got, (
                f"{cli}: the recorded row says {want} pairs and the replay produces {got}. The "
                f"example pairs after the colon are illustration and are NOT graded; these are")


def test_a_cli_the_record_calls_UNCHANGED_really_is(rig, capsys):
    """The other half, and the half that caught the capped model: antigravity was the record's
    worst-affected CLI and is not affected at all. "These are unchanged" is the falsifiable claim;
    "three CLIs are affected" is not."""
    assert "antigravity" in SCROLLBACK_WIRING_COST["unchanged"]
    assert _wiring_delta(rig, "antigravity", capsys) == {}, (
        "antigravity is listed as unchanged and the wiring changes something for it")


def test_the_two_capture_models_actually_differ_or_the_delta_measures_nothing(rig):
    """A delta between two identical models is empty whatever the corpus does. Executed on the
    models themselves, so a future edit that quietly makes them the same fails here rather than
    silently emptying every row of the record."""
    cur = {"screen": "VISIBLE", "history": ["older", "VISIBLE"]}
    assert rig._capture_model(cur, scrollback=400) == "VISIBLE"
    assert rig._capture_model(cur) == "VISIBLE"
    assert rig._scrollback_capture_model(cur, scrollback=400) == "older\nVISIBLE"
    assert rig._scrollback_capture_model(cur, scrollback=1) == "older\nVISIBLE", (
        "the measuring model treats the value as a row budget — that is the pre-ptyd model that put "
        "two wrong rows in this record")
    assert rig._scrollback_capture_model(cur, scrollback=0) == "older\nVISIBLE", (
        "0 is falsy and `is not None` is the test — a truthy check answers the visible screen")
    assert rig._scrollback_capture_model(cur) == "VISIBLE"


def test_the_record_says_which_of_its_rows_the_suite_actually_re_derives():
    """A bounded coverage that does not say what it dropped reads as complete — measured: kimi,
    the record's largest row and the one the capped model overstated six-fold, was in neither the
    rationale nor the commit message, and an audit had to find it by grepping the calls."""
    rec = SCROLLBACK_WIRING_COST
    derived, skipped = set(rec["re_derived_by_the_suite"]), set(rec["not_re_derived"])
    delta = set(rec["delta"])
    assert not (derived & skipped), "a row is both re-derived and skipped"
    assert delta <= derived | skipped, (
        f"rows in the record that the coverage note does not account for: "
        f"{sorted(delta - (derived | skipped))}")
    for cli, why in rec["not_re_derived"].items():
        assert len(why) > 40, f"{cli}: skipped with no reason — that is the omission, restated"

    # The claim is the easy half to write, so it is not a claim: the re-derivation test iterates
    # this exact tuple, and every name in it must be a row the record actually carries (or
    # antigravity, whose row is the empty one).
    for cli in derived:
        assert cli in delta or cli in rec["unchanged"], (
            f"{cli} is listed as re-derived and is not in the record at all")


def _wired_growth_clusters(rig, cli, capsys):
    """The growing replies one WIRED replay of `cli` produces, as the record spells them.

    Spies on the rig's own `_growing_prefix_pairs` rather than recomputing from the sections: the
    pairs the DETECTOR returned are the thing the record is about, bars and all. Reading the rig's
    printed detail line instead is what produced a wrong record — it truncates at four pairs.
    """
    real_model, real_pairs = rig._capture_model, rig._growing_prefix_pairs
    seen = []

    def spy(texts, **kw):
        res = real_pairs(texts, **kw)
        seen.append(([tuple(p) for p in res], [len(x) for x in texts]))
        return res

    try:
        rig._capture_model = rig._scrollback_capture_model
        rig._growing_prefix_pairs = spy
        _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig._capture_model, rig._growing_prefix_pairs = real_model, real_pairs

    pairs, lens = max(seen, key=lambda s: len(s[0])) if seen else ([], [])
    parent = {}

    def root(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    for i, j in pairs:
        a, b = root(i), root(j)
        if a != b:
            parent[a] = b
    groups = {}
    for i, j in pairs:
        groups.setdefault(root(i), []).append((i, j))
    out = []
    for members in groups.values():
        idx = sorted({i for i, _ in members} | {j for _, j in members})
        out.append((idx[0], len(members), (lens[idx[0]], lens[idx[-1]])))
    return tuple(sorted(out))


@pytest.mark.parametrize("cli", WIRING_GROWTH_CLUSTERS["re_derived_by_the_suite"])
def test_the_growth_structure_the_wiring_exposes_is_RE_DERIVED(rig, capsys, cli):
    """THE MEASUREMENT THAT WAS LABELLED MEASURED AND WAS NOT. `constraints` said kimi's 17 pairs
    were "SIX stages of ONE reply... roughly two replies"; there are FOUR growing replies, and the
    six-stage cluster contributes 10 pairs rather than the 15 the stated arithmetic implies,
    because the non-adjacent bar rejects five of its own. Every number in that sentence but the
    stage list was wrong, and nothing in the suite could have said so — the six shape tests grade
    dates, corpus completeness, check names, waivability, the blocker and the payoff.

    The three PRODUCTION_CADENCE_OPEN entries the wiring needs get written from this structure, so
    it is graded on the same replay the delta rows are."""
    assert _wired_growth_clusters(rig, cli, capsys) == WIRING_GROWTH_CLUSTERS["clusters"][cli], (
        f"the recorded growth structure for {cli} is not what the corpus produces. Re-measure and "
        f"rewrite the row — and check what the three entries claim, because they are written from "
        f"this")


def test_the_growth_record_accounts_for_every_cli_the_delta_names():
    """A structure record that quietly covers two of three rows reads as covering the wiring."""
    rec = WIRING_GROWTH_CLUSTERS
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec["measured"])
    assert set(rec["clusters"]) == set(SCROLLBACK_WIRING_COST["delta"]), (
        f"the growth record covers {sorted(rec['clusters'])} and the delta names "
        f"{sorted(SCROLLBACK_WIRING_COST['delta'])}")
    derived, skipped = set(rec["re_derived_by_the_suite"]), set(rec["not_re_derived"])
    assert not (derived & skipped)
    assert derived | skipped == set(rec["clusters"]), "a row is neither re-derived nor explained"
    for cli, why in rec["not_re_derived"].items():
        assert len(why) > 40, f"{cli}: skipped with no reason"
    for cli, clusters in rec["clusters"].items():
        assert clusters, f"{cli}: recorded with no growing reply at all"
        for first, npairs, (a, b) in clusters:
            assert npairs >= 1 and b > a, f"{cli}: cluster at {first} is not a growth"


def test_the_two_records_agree_about_how_many_pairs_there_are():
    """kimi's clusters sum to 10+1+5+1 = 17 and its delta row says 17 — and nothing said they
    had to. Two records describing the same replay, agreeing by hand, is the shape that produced
    a 2x disagreement about hermes' runtime one field over. Neither is re-derived from the other;
    this asserts they cannot part company."""
    for cli, clusters in WIRING_GROWTH_CLUSTERS["clusters"].items():
        rows = [r for r in SCROLLBACK_WIRING_COST["delta"].get(cli, ())
                if r.startswith("no growing-prefix")]
        assert len(rows) == 1, f"{cli}: {len(rows)} growing-prefix rows in the delta"
        counts = _pair_counts_in(rows[0].partition(" — ")[2])
        assert counts, f"{cli}: the delta row carries no parseable pair count"
        assert counts[0] == sum(n for _f, n, _l in clusters), (
            f"{cli}: the delta row says {counts[0]} pairs and the growth record's clusters sum "
            f"to {sum(n for _f, n, _l in clusters)}")


def test_the_timing_record_is_ranges_and_nothing_restates_a_figure():
    """ONE NUMBER. The delta record said "~35s per blind+wired pair" and the growth record said
    "~18s for the wired replay alone" — the same measurement, restated by hand in two places, 2x
    apart, with the newer one wrong. Both cite `WIRING_REPLAY_SECONDS` now; this fails if anybody
    inlines a figure back into a rationale."""
    import re as _re

    rec = WIRING_REPLAY_SECONDS
    assert _re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec["measured"])
    assert set(rec["wired"]) == set(SCROLLBACK_WIRING_COST["delta"]), (
        "the timing record does not cover the same CLIs as the delta")
    for cli, (lo, hi) in rec["wired"].items():
        assert 0 < lo < hi, f"{cli}: {(lo, hi)} is not a range — a point is how a `~` hid a 2x gap"
    for record in (SCROLLBACK_WIRING_COST, WIRING_GROWTH_CLUSTERS):
        for cli, why in record["not_re_derived"].items():
            # NO DIGITS AT ALL, which is a wider rule than the defect and deliberately so. The
            # first version matched `~?\d+(\.\d+)?\s*s\b` — "35s" and "~18s", the two wordings
            # that had actually been wrong — and an audit walked straight past it with "about 35
            # seconds", which cites the shared record AND contradicts it in the same sentence.
            # That is the fifth guard in this thread fitted to the exact form of the last
            # offender, so this one is not about seconds: a rationale for NOT measuring something
            # carries no figures, and the shared record carries all of them.
            #
            # RESIDUAL LIMIT, named rather than implied: a number spelled out in words
            # ("thirty-five seconds") passes. Catching that means a word list, which is the same
            # fitted-guard mistake one level down.
            assert not _re.search(r"\d", why), (
                f"{cli}: a figure is inlined in a rationale again ({why!r}) — cite "
                f"WIRING_REPLAY_SECONDS instead, which is the whole point of it existing")
            assert "WIRING_REPLAY_SECONDS" in why, f"{cli}: skipped without citing the timings"


def _pair_shape_claims(text: str):
    """Every ``N (a adjacent, b non-adjacent)`` in `text`, as (total, adjacent, non_adjacent)."""
    import re as _re

    return [(int(a), int(b), int(c)) for a, b, c in
            _re.findall(r"(\d+)\s*\((\d+) adjacent, (\d+) non-adjacent\)", str(text))]


def _strings_in(obj):
    """Every string anywhere in a nested record, with a rough path for the message."""
    out = []

    def walk(node, path):
        if isinstance(node, str):
            out.append((path, node))
        elif isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}[{k!r}]")
        elif isinstance(node, (list, tuple)):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")

    walk(obj, "")
    return out


def test_no_field_restates_a_pair_COUNT_that_disagrees_with_the_graded_copy():
    """THE SCOPE, which did not generalise when the pattern did.

    The no-inlined-figure rule iterates `not_re_derived` — two strings, both hermes — while the
    kimi measurement appears THREE times: the delta row (graded since the last pass),
    `drift_since_2026_08_04[0]` and `constraints[0]`. An audit edited both of the latter to
    99 (40, 59) and the suite stayed green. That is the same two-places-one-measurement shape
    that produced the 2x hermes gap, in the same record, one field over — and `drift` exists
    specifically to record what a number USED to be, which makes it the field most likely to be
    edited by hand and least likely to be re-checked.

    `constraints[0]`'s restatement is GONE rather than graded — it now makes its point and cites
    the delta row. This covers the rest: wherever the canonical shape appears, it must agree.

    RESIDUAL LIMIT, named: a restatement spelled some other way ("five adjacent and twelve
    non-adjacent") is not caught. `drift` is history by construction, so it cannot be put under
    the no-digit rule, and a list of spellings is the fitted-guard mistake this thread has made
    five times.
    """
    for record_name, record in (("SCROLLBACK_WIRING_COST", SCROLLBACK_WIRING_COST),
                                ("WIRING_GROWTH_CLUSTERS", WIRING_GROWTH_CLUSTERS)):
        for path, text in _strings_in(record):
            if record_name == "SCROLLBACK_WIRING_COST" and path.startswith("['delta']"):
                continue          # the graded copy itself — compared against a replay, not here
            claims = _pair_shape_claims(text)
            if not claims:
                continue
            named = [c for c in SCROLLBACK_WIRING_COST["delta"] if c in text]
            assert len(named) == 1, (
                f"{record_name}{path} states a pair count and names {named or 'no CLI'} — a "
                f"figure nobody can attribute is a figure nobody can check")
            # `[0]` assumed the growing-prefix row is first; every CLI has exactly one delta row
            # today so it agreed, and the safe idiom was three tests away. An audit noted it in
            # passing rather than filing it — taking it while I am in here.
            graded = [r for r in SCROLLBACK_WIRING_COST["delta"][named[0]]
                      if r.startswith("no growing-prefix")]
            assert len(graded) == 1, f"{named[0]}: {len(graded)} growing-prefix rows in the delta"
            want = _pair_counts_in(graded[0].partition(" — ")[2])
            for claim in claims:
                assert claim == want, (
                    f"{record_name}{path} says {claim} for {named[0]} and the graded delta row "
                    f"says {want}. One of them was edited by hand; re-measure, do not reconcile")


def test_that_scope_check_covers_more_than_the_two_strings_that_were_wrong():
    """A scope that reaches only the fields the last audit named is the defect it is fixing. This
    fails if the record stops carrying a restatement anywhere outside the graded delta row —
    which would mean the check above has nothing left to grade and should be retired, not left
    looking like coverage."""
    outside = [(path, text) for path, text in _strings_in(SCROLLBACK_WIRING_COST)
               if _pair_shape_claims(text) and not path.startswith("['delta']")]
    assert outside, (
        "no field outside the delta row restates a pair count any more — good, and this check is "
        "now vacuous. Retire it deliberately rather than leaving it as apparent coverage")


def _common_prefix_len(a: str, b: str) -> int:
    n = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        n += 1
    return n


def _wired_assistant_lengths(rig, cli, capsys):
    """The assistant section lengths one WIRED replay produces, in order."""
    real_model, real_pairs = rig._capture_model, rig._growing_prefix_pairs
    seen = []

    def spy(texts, **kw):
        seen.append(list(texts))
        return real_pairs(texts, **kw)

    try:
        rig._capture_model = rig._scrollback_capture_model
        rig._growing_prefix_pairs = spy
        _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig._capture_model, rig._growing_prefix_pairs = real_model, real_pairs
    texts = max(seen, key=len) if seen else []
    return texts


def test_the_repaint_run_is_ONE_reply_and_the_cluster_split_is_the_rules_doing(rig, capsys):
    """THE OPEN QUESTION THIS RECORD CARRIED FOR THREE PASSES, answered by measurement.

    "Is asst[18] -> asst[22] the window-derived `pos` at all, or a different defect wearing the
    same check name?" Neither: asst[10] through asst[22] are thirteen captures of ONE reply. The
    split into two clusters is what an exact-prefix rule does to a repainting pane, not what the
    pane did — only ONE adjacent pair in the run is a true prefix, and a later capture can be
    SHORTER than an earlier one.

    That is load-bearing for the root fix and not just for the record: a divergent re-render
    cannot be repaired by anchoring `pos` on the ledger, because the later capture does not start
    with the earlier one, so replace-on-grow has nothing to match."""
    rec = WIRING_REPAINT_RUN["kimi"]
    lo, hi = rec["sections"]
    texts = _wired_assistant_lengths(rig, "kimi", capsys)
    assert len(texts) > hi, f"the replay produced {len(texts)} sections, fewer than asst[{hi}]"

    # THE BOUNDARY IS DERIVED HERE, not read from the record and then confirmed. The first version
    # asserted the recorded members share a 200-character head — which any SUBSET satisfies, so it
    # graded the selection and never the boundary, and the selection was one section short.
    # Membership is the echoed prompt line: the maximal consecutive block that begins with it.
    prompt = texts[lo].split("\n", 1)[0]
    assert len(prompt) > 20, f"the first line is not a prompt echo: {prompt!r}"
    members = [i for i, t in enumerate(texts) if t.startswith(prompt)]
    assert members == list(range(members[0], members[-1] + 1)), (
        f"the sections sharing that prompt are not consecutive: {members}")
    assert (members[0], members[-1]) == (lo, hi), (
        f"the run under its own criterion is asst[{members[0]}..{members[-1]}] and the record "
        f"says asst[{lo}..{hi}] — the boundary is the measurement, not the members you picked")
    # No separate maximality assertion: `members` is computed over EVERY section, so a section
    # before `lo` that began with the prompt would be in it and the equality above would fail.
    # The audit suggested `not texts[lo - 1].startswith(prompt)` as the one-line fix; deriving the
    # whole run subsumes it, and a revert confirmed the extra line cannot fail — which makes it a
    # check that is not one.

    run = texts[lo:hi + 1]
    # ONE REPLY, not one TURN. The block rule above is satisfied by every capture of this turn,
    # including a retry or a second reply — which is the shape a repainting pane produces and the
    # thing "one reply" is asserting is not happening. What separates them is shared REPLY text
    # past the echo.
    assert len(prompt) == rec["prompt_chars"], (
        f"the prompt echo is {len(prompt)} chars, recorded {rec['prompt_chars']}")
    shared = min(_common_prefix_len(run[0], t) for t in run)
    assert shared == rec["shared_prefix"], (
        f"the members share {shared} characters, recorded {rec['shared_prefix']}")
    # PAST THE ECHO AND ITS NEWLINE. `> len(prompt)` is satisfied by ONE character, and that
    # character is the "\n" every capture of the turn shares — so a second reply that diverges at
    # its first word would have passed. Found by simulating exactly that: two texts sharing a
    # 16-character prompt line scored 17 and cleared the bar.
    assert shared > len(prompt) + 1, (
        f"the members share {shared} characters against a {len(prompt)}-character prompt echo — "
        f"that is the echo and its newline, so this is one TURN captured repeatedly and the "
        f"record's 'one reply' is not shown")
    # RESIDUAL, named: a second reply that opened with the same phrase would clear this too. There
    # is no threshold that separates "same reply" from "two replies starting alike" in general —
    # what there is, is the MARGIN, and `shared_prefix` records it (121 against 56, so 65
    # characters of reply text) so a future re-measurement that shrinks it is visible rather than
    # silently still-passing.

    assert tuple(len(t) for t in run) == rec["lens"], (
        f"the recorded lengths are not what the replay produces: {[len(t) for t in run]}")
    exact = sum(1 for a, b in zip(run, run[1:]) if b.startswith(a))
    assert exact == rec["adjacent_exact_prefixes"], (
        f"{exact} adjacent captures are exact prefixes, recorded {rec['adjacent_exact_prefixes']}")
    assert exact < len(run) - 1, (
        "every adjacent capture is an exact prefix, so this run is a clean growth after all and "
        "the divergence claim — which the root-fix argument rests on — is no longer true")
    assert any(len(b) < len(a) for a, b in zip(run, run[1:])), (
        "no capture is shorter than its predecessor; 'the pane re-renders rather than extends' "
        "is the claim, and a monotone run does not show it")


#: The CLOSED vocabulary of increment readings, each keyed to what must be true of the row it
#: cites. The reading itself is a judgement — the product cannot make this call, which is the
#: finding recorded above — but a judgement that can say the OPPOSITE of its own evidence is not a
#: record of anything. An audit swapped the two readings, left every `increment_first_row` in
#: place, and the suite stayed green: the record said hermes' story prose was "a tool result" and
#: qwen's edit failure was "prose continuing the story".
#:
#: WHAT IS CHECKABLE, measured over both cited rows and both full rows:
#:     signal              qwen   hermes
#:     tool vocabulary     True   False      <- separates them on the RECORDED 49-char prefix
#:     a filesystem path   True   False      <- only on the full row, so not usable here
#:     leading verdict     True   False
#: The vocabulary signal is the one that works on what the record actually stores.
#:
#: RESIDUAL, named: this is a word list over two known rows, which is the fitted-guard shape this
#: run has filed six of. It is not a defect detector — it is a consistency link between a label
#: and the evidence under it — and a new CLI whose row needs a word the list does not have will
#: FAIL here rather than pass quietly, which is the failure direction to want.
_TOOL_RESULT_SIGNAL = (r"\b(?:old_string|new_string|Failed to (?:edit|read|write)|"
                       r"occurrences? found|exit code|No such file)\b")

_INCREMENT_READINGS = {
    "a tool result": True,
    "prose continuing the story": False,
}


def _reads_as_tool_result(row: str) -> bool:
    import re as _re

    return bool(_re.search(_TOOL_RESULT_SIGNAL, str(row)))


def _repaint_clis(rec=None):
    rec = rec or WIRING_REPAINT_RUN
    return {k: v for k, v in rec.items() if isinstance(v, dict) and "chain_shape" in v}


def test_the_repaint_record_covers_EVERY_cli_the_wiring_affects():
    """THE ACCOUNTING THAT COULD NOT SEE AN ABSENCE. It asserted "every CLI present is a real
    delta row" and never the other direction, so emptying the record left it green — measured by
    an audit, and it read as "the repaint analysis" while covering one of three.

    Both sibling records close this with a set equality. This is that, plus the re-derived/skipped
    split the others carry, so a row can be absent from the SUITE but never from the RECORD."""
    rec = WIRING_REPAINT_RUN
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec["measured"])
    bodies = _repaint_clis()
    assert set(bodies) == set(SCROLLBACK_WIRING_COST["delta"]), (
        f"the repaint record covers {sorted(bodies)} and the wiring affects "
        f"{sorted(SCROLLBACK_WIRING_COST['delta'])}")
    derived, skipped = set(rec["re_derived_by_the_suite"]), set(rec["not_re_derived"])
    assert not (derived & skipped)
    assert derived | skipped == set(bodies), "a row is neither re-derived nor explained"
    for cli, why in rec["not_re_derived"].items():
        assert len(why) > 40 and "WIRING_REPLAY_SECONDS" in why, f"{cli}: skipped without a reason"
        assert not re.search(r"\d", why), f"{cli}: a figure is inlined in a rationale again"
    for cli, body in bodies.items():
        lo, hi = body["sections"]
        assert hi - lo + 1 == len(body["lens"]), (
            f"{cli}: the section range and the length list disagree")
        assert body["chain_shape"] in ("repaint", "monotone"), body["chain_shape"]


def test_the_derived_shape_splits_kimi_from_the_other_two():
    """The DERIVABLE claim, and only that. The previous version asserted the three labels differ
    — the record graded against itself, which catches a relabel and cannot catch a wrong label.
    What the capture stream actually shows is a two-way split: kimi repaints, the other two are
    monotone chains."""
    shapes = {cli: body["chain_shape"] for cli, body in _repaint_clis().items()}
    assert shapes.get("kimi") == "repaint", shapes
    assert {c for c, v in shapes.items() if v == "monotone"} == {"hermes", "qwen"}, shapes


def test_the_increment_reading_is_labelled_a_judgement_and_carries_its_evidence():
    """`increment_reading` is what a PERSON sees in the text the later section adds, and it is the
    claim the wiring's cost turns on — whether qwen's row is a growing-prefix defect at all. It is
    not derived, because the product cannot derive it (see the test below), so what is graded is
    that the reading carries a quotable first row rather than standing on its own."""
    for cli, body in _repaint_clis().items():
        if body["chain_shape"] != "monotone":
            continue
        reading = body.get("increment_reading")
        assert reading in _INCREMENT_READINGS, (
            f"{cli}: {reading!r} is not in the closed vocabulary {sorted(_INCREMENT_READINGS)} — "
            f"a new reading needs a checkable signal before it can be recorded")
        row = body.get("increment_first_row") or ""
        assert len(row) > 20, f"{cli}: the reading cites no row, so nobody can check it"
        # AND THE READING MUST AGREE WITH THE ROW IT CITES. Without this the two readings can be
        # swapped with every row left in place and nothing notices — measured.
        assert _reads_as_tool_result(row) is _INCREMENT_READINGS[reading], (
            f"{cli}: the record reads its increment as {reading!r} and the row it cites, "
            f"{row[:60]!r}, says otherwise")


def test_the_product_cannot_tell_a_tool_result_from_a_reply_HERE(rig):
    """WHY THE READING IS A JUDGEMENT, measured — and it is a finding rather than an excuse.

    qwen's increment opens "Failed to edit, 0 occurrences found for old_string in /tmp/..." — a
    tool result sitting in the conversation. `chain.route_output` returns ONE `assistant` span for
    it, and `classify_row` calls every row `assistant`. The stage that exists to keep tool
    material out of the conversation does not see this shape.

    If that changes, this test fails — which is the signal to re-derive the readings from the
    router instead of reading them, and to revisit whether qwen's row belongs in the wiring's cost
    at all."""
    from chat_history import chain

    row = WIRING_REPAINT_RUN["qwen"]["increment_first_row"]
    assert chain.classify_row(row) == chain.ASSISTANT, (
        f"the router now classifies {row[:40]!r} as {chain.classify_row(row)} rather than "
        f"assistant — re-derive the increment readings from the product and re-open whether "
        f"qwen's row is a growing-prefix defect")
    routed = chain.route_output(row)
    assert not [sp for sp in routed.spans if sp.owner != chain.ASSISTANT], (
        "the chain stage now takes this row out of the conversation — the same re-derivation "
        "applies")


@pytest.mark.parametrize("cli", [c for c in WIRING_REPAINT_RUN["re_derived_by_the_suite"]
                                 if c != "kimi"])
def test_a_non_echo_run_is_the_maximal_exact_prefix_chain(rig, capsys, cli):
    """hermes and qwen do not echo the user prompt into the assistant section, so kimi's criterion
    does not apply. Their run is derived instead as the maximal consecutive chain where each
    section is an exact prefix of the next — and there is exactly ONE in the whole replay, so it
    is not a selection either."""
    body = WIRING_REPAINT_RUN[cli]
    texts = _wired_assistant_lengths(rig, cli, capsys)
    chains, i = [], 0
    while i < len(texts):
        j = i
        while j + 1 < len(texts) and texts[j + 1].startswith(texts[j]):
            j += 1
        if j > i:
            chains.append((i, j))
        i = j + 1
    assert len(chains) == 1, f"{cli}: {len(chains)} maximal exact-prefix chains, expected one"
    assert chains[0] == body["sections"], f"{cli}: the chain is {chains[0]}, recorded {body['sections']}"
    lo, hi = chains[0]
    assert tuple(len(t) for t in texts[lo:hi + 1]) == body["lens"]
    # ...and NOT a repaint: every step grows and none diverges, which is what makes it a different
    # shape from kimi's run rather than the same defect measured on a shorter capture.
    assert all(len(b) > len(a) for a, b in zip(texts[lo:hi + 1], texts[lo + 1:hi + 1])), (
        f"{cli}: a capture is not longer than its predecessor — that is kimi's shape, not this "
        f"one, and the record says they differ")
    # AND THE QUOTE UNDER THE READING. `increment_reading` is a judgement; what can be graded is
    # that the row it cites is really the first thing the later section adds, so the judgement is
    # about this corpus and not about a sentence somebody remembered.
    increment = texts[hi][len(texts[lo]):]
    first = next((r for r in increment.splitlines() if r.strip()), "")
    assert first.startswith(body["increment_first_row"]), (
        f"{cli}: the record cites {body['increment_first_row']!r} and the increment opens "
        f"{first[:60]!r}")


@pytest.mark.parametrize("key", sorted(STREAM_OWNERSHIP_UNSEEN),
                         ids=[f"{c}:{k[:20]}" for c, k in sorted(STREAM_OWNERSHIP_UNSEEN)])
def test_a_defect_the_check_cannot_see_is_still_there_and_still_unseen(rig, capsys, key):
    """BOTH ENDS, on a shipped-configuration replay, because either moving matters.

    The leak is PRESENT: the row is in the durable markdown the gate reads. If it stops being
    there, this fails and the entry must be retired — a defect that quietly fixes itself is how a
    record becomes fiction.

    The check is BLIND: `is_tool_or_code_row` returns False on that row while returning True for
    the row shapes it was built for. If it learns to see it, this fails too, and the entry moves
    to STREAM_OWNERSHIP_OPEN with a fresh count — which is that map's own rule.

    And the gate PASSES throughout, which is the whole finding: the product is wrong and the
    non-waivable check that exists for exactly this says nothing."""
    cli, check = key
    rec = STREAM_OWNERSHIP_UNSEEN[key]
    row = rec["leaked_row"]

    lines = []
    real = rig.is_tool_or_code_row
    rig.is_tool_or_code_row = lambda ln: (lines.append(ln), real(ln))[1]
    try:
        results = _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig.is_tool_or_code_row = real

    assert lines, "the gate scanned no markdown at all — this test measured nothing"
    hits = [ln for ln in lines if row in ln]
    assert hits, (
        f"{cli}: {row!r} is no longer in the durable conversation. If the leak is fixed, retire "
        f"this entry; if the markdown changed shape, re-measure it")
    assert not any(real(ln) for ln in hits), (
        f"{cli}: the detector now sees {row!r}. Move this entry to STREAM_OWNERSHIP_OPEN with a "
        f"fresh count — its rule is that a listed defect the check can see must be pinned there")
    assert results[check][0], (
        f"{cli}: {check!r} is failing now. That is better than this entry describes — re-measure "
        f"and move it")


_TURN_HEADER = re.compile(r"^##\s.*-\s(assistant|user)\s*$")


def _durable_assistant_turns(rig, cli, capsys):
    """The assistant turn BODIES the gate reads, split on the store's own turn headers."""
    lines = []
    real = rig.is_tool_or_code_row
    rig.is_tool_or_code_row = lambda ln: (lines.append(ln), real(ln))[1]
    try:
        _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig.is_tool_or_code_row = real
    out, cur, role = [], [], None
    for line in lines:
        m = _TURN_HEADER.match(line.strip())
        if m:
            if role == "assistant" and cur:
                out.append("\n".join(cur).strip())
            role, cur = m.group(1), []
        else:
            cur.append(line)
    if role == "assistant" and cur:
        out.append("\n".join(cur).strip())
    return [t for t in out if t]


_FURNITURE_CHARS = re.compile("[" + "│┃┊█▌▐❙⎿└╰╭" + "]")


def _flat(text):
    """Pane furniture out, whitespace collapsed — so a wrapped line and a padded one compare."""
    return re.sub(r"\s+", " ", _FURNITURE_CHARS.sub(" ", text)).strip()


def _blind_screens_and_history(rig, cli, capsys):
    """Every screen the BLIND capture model was handed, and the durable history it produced.

    The screens are the whole point: the recorder READ each of them. Anything on one of them and
    not in the history is something the blind path had and dropped — no scrollback, no wired ring.
    """
    screens, lines = [], []
    real_capture, real_row = rig._capture_model, rig.is_tool_or_code_row
    rig.is_tool_or_code_row = lambda ln: (lines.append(ln), real_row(ln))[1]

    def capture(cur, **kw):
        shot = real_capture(cur, **kw)
        screens.append(shot)
        return shot

    rig._capture_model = capture
    try:
        _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig._capture_model = real_capture
        rig.is_tool_or_code_row = real_row
    return [_flat(s) for s in screens], _flat(" ".join(lines))


_ROLE_HEADER = re.compile(r"^##\s.*-\s(assistant|user)\b")


def _turns_by_role(rig, cli, capsys):
    lines = []
    real = rig.is_tool_or_code_row
    rig.is_tool_or_code_row = lambda ln: (lines.append(ln), real(ln))[1]
    try:
        _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig.is_tool_or_code_row = real
    seq, cur, role = [], [], None
    for line in lines:
        m = _ROLE_HEADER.match(line.strip())
        if m:
            if role and cur:
                seq.append((role, "\n".join(cur).strip()))
            role, cur = m.group(1), []
        else:
            cur.append(line)
    if role and cur:
        seq.append((role, "\n".join(cur).strip()))
    return [(r, t) for r, t in seq if t.strip()]


@pytest.mark.parametrize("cli", sorted(BLIND_HISTORY_FIDELITY))
def test_the_turn_structure_is_wrong_in_three_different_ways(rig, capsys, cli):
    """FAITHFUL, measured per CLI. Six prompts should give six assistant turns; kimi does and its
    content is cut, grok gives FIVE, claude gives 53.

    An audit found all three while mapping the CLIs — nothing in this suite was asking. Both ends
    are pinned: the counts must hold, and the gate must stay GREEN, because a green gate over a
    history that lost a whole reply is the finding rather than the numbers."""
    rec = BLIND_HISTORY_FIDELITY[cli]
    seq = _turns_by_role(rig, cli, capsys)
    users = [t for r, t in seq if r == "user"]
    assistants = [t for r, t in seq if r == "assistant"]
    assert len(users) == rec["user"], f"{cli}: {len(users)} user turns, recorded {rec['user']}"
    assert len(assistants) == rec["assistant"], (
        f"{cli}: {len(assistants)} assistant turns, recorded {rec['assistant']}. If this moved "
        f"toward {rec['user']} the recorder improved — re-measure and retire the entry")
    if "head_opens" in rec:
        longest = max(assistants, key=len)
        assert _flat(longest).startswith(rec["head_opens"]), (
            f"{cli}: the longest reply now opens {_flat(longest)[:70]!r}, not on the recorded "
            f"mid-sentence HEAD truncation")
    if "spliced" in rec:
        assert any(rec["spliced"] in t for t in assistants), (
            f"{cli}: the spliced {rec['spliced']!r} is gone from the assistant turns — if the "
            f"tearing is fixed, retire this entry")
    # THE NON-WAIVABLE CHECKS ONLY. grok carries the same recorded code_history waiver qwen does —
    # it worked the arc through shell, so the corpus holds no Write row — and that is in
    # KNOWN_LIMITS, not in REQUIRED. Asserting "nothing fails" swept it in and made this test fail
    # for a reason that has nothing to do with turn structure.
    results = _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    failing = sorted(k for k, (ok, _l) in results.items() if not ok and k in REQUIRED)
    assert not failing, (
        f"{cli}: non-waivable {failing} now fail. A green gate over this history is the finding; "
        f"if a completeness or fidelity check landed, move this record to a closed one")


@pytest.mark.parametrize("cli", sorted(BLIND_CHAIN_RECOVERABLE))
def test_the_blind_path_was_shown_the_missing_text_and_dropped_it(rig, capsys, cli):
    """THE OPERATOR'S GOAL, MEASURED — and the first per-reply completeness check in this suite.

    Everything here happens on the BLIND path. The capture model is handed one screen at a time
    and the durable history is what it kept; the question is whether the text it lost was ever in
    front of it. It was, on seven screens.

    BOTH ENDS. The phrases must still be ON the screens — if they are not, the corpus changed and
    the whole record needs re-measuring. And they must still be ABSENT from the history — the day
    chaining lands this fails, and that failure is the criterion being met, not broken."""
    rec = BLIND_CHAIN_RECOVERABLE[cli]
    screens, history = _blind_screens_and_history(rig, cli, capsys)
    assert screens and history, f"{cli}: nothing was captured — this test measured nothing"
    assert len(screens) == rec["screens_shown"], (
        f"{cli}: the recorder was handed {len(screens)} screens, recorded {rec['screens_shown']}")

    for phrase, on_screens in rec["phrases"]:
        carrying = [i for i, s in enumerate(screens) if phrase in s]
        assert len(carrying) == on_screens, (
            f"{cli}: {phrase!r} is on {len(carrying)} screens, recorded {on_screens}")
        assert phrase not in history, (
            f"{cli}: {phrase!r} IS in the durable history now. If the captures are being chained, "
            f"this entry is met — retire it and move COMPLETE toward closed")

    lo, hi = rec["window"]
    words = " ".join(screens[lo:hi]).split()
    phrases = {" ".join(words[i:i + 8]) for i in range(max(0, len(words) - 8))}
    absent = {p for p in phrases if p not in history}
    assert len(phrases) == rec["phrases_on_those_screens"], (
        f"{cli}: {len(phrases)} phrases on screens {lo}-{hi - 1}, recorded "
        f"{rec['phrases_on_those_screens']}")
    assert len(absent) == rec["absent_from_the_durable_history"], (
        f"{cli}: {len(absent)} of them are absent from the history, recorded "
        f"{rec['absent_from_the_durable_history']}")
    assert absent, (
        f"{cli}: nothing on those screens is missing from the history any more — that is the goal "
        f"met, and this record should be retired rather than left passing")


def _merge_screens(texts, *, probe, first):
    """The splice the prototypes converged on: locate the new screen's head in the accumulator and
    replace from there. `first`/`rfind` is the DISCRIMINATOR — not the probe length."""
    acc = texts[0]
    for t in texts[1:]:
        i = acc.find(t[:probe]) if first else acc.rfind(t[:probe])
        acc = acc[:i] + t if i != -1 else acc + " " + t
    return acc


#: THE NAME A PRODUCT MERGE MUST TAKE. The metric below can only judge what it MEASURES, and an
#: audit caught it claiming otherwise: its four variants are built inside the test, so a splice
#: written in `chat_history/` would change none of them and the ordering would hold whether the
#: real merge were excellent or catastrophic. So the candidate has to be IN the measured set, and
#: the test looks for it by name — and fails if a merge lands under any OTHER name, which is the
#: only way "the suite will judge it" can be true before the thing exists.
_PRODUCT_MERGE_NAME = "merge_captures"


def chain_module_for_scope():
    from chat_history import chain                                       # noqa: PLC0415
    return chain


def _product_merge():
    """The product's screen merge, or ``None`` while there is not one."""
    return getattr(chain_module_for_scope(), _PRODUCT_MERGE_NAME, None)


def _merge_shaped_names():
    """Public names in ``chain`` that look like a merge. A candidate landing under a name this
    test does not grade is the failure mode the name pin exists for."""
    from chat_history import chain                                       # noqa: PLC0415
    return sorted(n for n in dir(chain)
                  if not n.startswith("_") and "merge" in n.lower()
                  and n != _PRODUCT_MERGE_NAME)


def _windows(text):
    words = text.split()
    return [" ".join(words[i:i + 8]) for i in range(max(0, len(words) - 8))]


def _recovered_and_repeated(text, source=None):
    """(distinct, repeated, coverage, alien) for a merge, all from the blind screens alone.

    COVERAGE IS THE ONE THAT MATTERS AND IT REPLACED `distinct` AS THE BAR. Distinct measures
    VARIETY IN THE OUTPUT, not recovery of the input, and the two come apart under deletion: an
    audit post-processed rfind@60 to skip any window it had already emitted, which drops 1,705
    words mid-stream and MANGLES the prose — and scored (1,614 distinct, 0 repeated), passing a bar
    built on distinct. Deleting a word CREATES novel windows, so mangling raised the score; rfind@20
    with the same treatment reaches 1,616, more than rfind@60's honest 1,614. Coverage cannot be
    gamed that way: a window either was on a screen or it was not, and deletion only loses them.

    ALIEN IS REPORTED, NOT BARRED. Windows in the merge that no screen showed are mostly deletion
    artefacts — 193 of the gamed text's — but a CORRECT merge produces some too, at every junction
    where it stitches two screens: that text was never wholly on one screen. So a zero-alien bar
    would punish the thing it is meant to reward.
    """
    counts = {}
    for phrase in _windows(text):
        counts[phrase] = counts.get(phrase, 0) + 1
    distinct = len(counts)
    repeated = sum(1 for n in counts.values() if n > 1)
    if source is None:
        return distinct, repeated
    covered = len(set(counts) & source)
    return distinct, repeated, covered, distinct - covered


def test_recovery_and_de_duplication_really_do_trade_off(rig, capsys):
    """THE RECORD'S NUMBERS, DERIVED — because they were typed, and typed numbers rot.

    This is also the whole substance of a retraction and its reversal. A merge was graded on "the
    three recorded phrases are present exactly once", every variant passed that bar including the
    crude concatenation at 64% duplication, and on that basis the trade-off was declared absent and
    removed from the record. It is not absent. The bar could not see it.

    So the metric is distinct phrases RECOVERED against phrases REPEATED, and the four variants
    have to keep separating, or the record above is describing a landscape that no longer exists.

    WHAT THIS DOES AND DOES NOT JUDGE. The four variants are built HERE, so on their own they rank
    prototypes and nothing else — a splice written in `chain` would change none of them, and an
    audit caught this test's own message implying it would. The candidate block at the end is what
    makes the claim true: the product's merge, when it exists, is measured on the same triple and
    must beat the frontier, and one landing under another name fails by name.
    """
    screens, _history = _blind_screens_and_history(rig, "kimi", capsys)
    assert len(screens) == BLIND_CHAIN_RECOVERABLE["kimi"]["screens_shown"]
    rec = BLIND_CHAIN_RECOVERABLE["kimi"]["merge_shape"]

    measured = {
        "crude_concatenation": (" ".join(screens),),
        "rfind_probe_60": (_merge_screens(screens, probe=60, first=False),),
        "rfind_probe_200": (_merge_screens(screens, probe=200, first=False),),
        "find_probe_60": (_merge_screens(screens, probe=60, first=True),),
    }
    for name, (text,) in measured.items():
        distinct, repeated = _recovered_and_repeated(text)
        assert (len(text), distinct, repeated) == rec[name], (
            f"{name}: measured {(len(text), distinct, repeated)}, recorded {rec[name]}")

    crude, rfind60, rfind200, find60 = (measured[k][0] for k in
                                        ("crude_concatenation", "rfind_probe_60",
                                         "rfind_probe_200", "find_probe_60"))
    assert rec["input_chars"] == len(crude), "the input is the crude concatenation's length"
    # THE TRADE-OFF ITSELF, as an ordering rather than four numbers: more de-duplication, less
    # recovered. If this ever stops holding, a merge has beaten the trade and the record is stale.
    order = [_recovered_and_repeated(t) for t in (crude, rfind60, rfind200, find60)]
    assert [r for _d, r in order] == sorted([r for _d, r in order], reverse=True), (
        f"duplication no longer falls across the variants: {order}")
    assert [d for d, _r in order] == sorted([d for d, _r in order], reverse=True), (
        f"recovery no longer falls with it — the trade-off is broken, which would be GOOD news "
        f"and means this record and its retraction history need rewriting: {order}")

    def phrases(t):
        w = t.split()
        return {" ".join(w[i:i + 8]) for i in range(max(0, len(w) - 8))}
    assert len(phrases(rfind60) - phrases(find60)) == rec["phrases_only_under_rfind"]

    # --- AND THE CANDIDATE, WHEN THERE IS ONE ----------------------------------------------
    #
    # Everything above grades four PROTOTYPES built in this file. An audit caught the test's own
    # message claiming more than that: a splice written in `chat_history/` changes none of these
    # four texts, so the ordering would hold whether the real merge were excellent or
    # catastrophic. The test can only judge what it measures.
    #
    # So: the moment a merge exists it is measured HERE, on the same triple, and it has to sit
    # INSIDE the frontier — strictly less duplication than the recovering end and strictly more
    # recovery than the de-duplicating one. That is what "beat the trade" means, stated as a
    # condition rather than as a hope.
    candidate = _product_merge()
    stray = _merge_shaped_names()
    assert not stray, (
        f"chat_history.chain has merge-shaped public names this test does not grade: {stray}. "
        f"A candidate must be called {_PRODUCT_MERGE_NAME!r} so it lands in the measured set — a "
        f"merge the metric cannot see is the exact gap this block was added to close")
    if candidate is None:
        # NOT a silent skip. The scope is asserted, so the day a merge appears this stops being
        # true and the block above starts grading it.
        assert not hasattr(chain_module_for_scope(), _PRODUCT_MERGE_NAME)
        return
    text = candidate(screens)
    source = set(_windows(" ".join(screens)))
    distinct, repeated, covered, alien = _recovered_and_repeated(text, source)
    chars = len(text)
    # THE MERGE PROTOTYPES ONLY. The crude concatenation covers 100% BY CONSTRUCTION — it is the
    # input, not a merge — so including it made the bar demand more than the source contains, i.e.
    # a wall. Caught here before shipping, which is the whole reason reachability gets checked.
    best_cover = max(_recovered_and_repeated(t, source)[2] for t in
                     (_merge_screens(screens, probe=60, first=False),
                      _merge_screens(screens, probe=200, first=False),
                      _merge_screens(screens, probe=60, first=True)))
    assert best_cover < len(source), "the prototypes cover everything; there is nothing to beat"
    # IT MUST BEAT EVERY PROTOTYPE ON COVERAGE AND REPEAT NOTHING. Two earlier bars failed:
    # "between the extremes" passed any middle by construction, and "dominate on DISTINCT" was
    # passed by a text that deletes 1,705 words, because deletion invents windows. Coverage of
    # what the screens actually showed cannot be inflated by deleting.
    #
    # REACHABILITY IS NOT DEMONSTRATED, and this card has shipped unreachable checks before, so it
    # is said rather than assumed. Three constructions were tried and all fall short:
    #   crude + sentence dedupe       cover 2230, repeat 789
    #   rfind@60 + sentence dedupe    cover 1495, repeat 187
    #   crude + run dedupe            cover 1427, repeat   0
    # The bar encodes what solving COMPLETE MEANS — recover more of the source than any prototype
    # while repeating nothing — not a point known to be occupied. If it turns out unreachable that
    # is a fact about the problem and belongs in this record, not a reason to lower it.
    assert covered > best_cover and repeated == 0, (
        f"{_PRODUCT_MERGE_NAME}: {chars} chars, covers {covered} of the {len(source)} windows the "
        f"screens showed ({alien} it invented), repeats {repeated}. It must cover MORE than every "
        f"prototype's best of {best_cover} and repeat nothing. Coverage is the bar because a text "
        f"that deletes words can raise `distinct` while covering less")


@pytest.mark.parametrize("cli", sorted(BLIND_CAPTURE_TRUNCATION))
def test_the_blind_capture_stops_mid_reply_and_every_check_still_passes(rig, capsys, cli):
    """THE MISSING GUARD. Nothing in this suite fails when a reply is CUT, and an audit had to
    point that out — every check reads what was captured, so a turn that stops mid-sentence looks
    exactly like a turn that ended there.

    BOTH ENDS, because either moving matters. The shortfall is PRESENT: the blind reply is the
    recorded length and ends on the recorded words. And it is a SHORTFALL: the same reply captured
    with scrollback wired is the recorded larger length and carries the continuation. If the blind
    capture starts recording the whole reply this fails, and the entry must be retired — which is
    the only way a record like this cannot outlive its defect.

    The lengths are pinned rather than a ratio because a ratio hides which side moved."""
    rec = BLIND_CAPTURE_TRUNCATION[cli]
    real = rig._capture_model
    blind = _durable_assistant_turns(rig, cli, capsys)
    try:
        rig._capture_model = rig._scrollback_capture_model
        wired = _durable_assistant_turns(rig, cli, capsys)
    finally:
        rig._capture_model = real
    assert blind and wired, f"{cli}: no assistant turns were recorded at all"

    b, w = max(blind, key=len), max(wired, key=len)
    assert len(b) == rec["blind_chars"], (
        f"{cli}: the longest blind reply is {len(b)} chars, recorded {rec['blind_chars']}")
    assert len(w) == rec["wired_chars"], (
        f"{cli}: the longest wired reply is {len(w)} chars, recorded {rec['wired_chars']}")
    assert b.endswith(rec["blind_tail"]), (
        f"{cli}: the blind reply now ends {b[-80:]!r}, not on the recorded mid-sentence stop")
    assert w.endswith(rec["wired_tail"]), (
        f"{cli}: the wired reply now ends {w[-80:]!r}, not on the recorded continuation")

    shared = _common_prefix_len(b, w)
    assert shared == rec["shared_prefix"], (
        f"{cli}: {shared} shared leading chars, recorded {rec['shared_prefix']}")
    assert shared > len(b) * 0.5, (
        f"{cli}: the two replies share only {shared} of {len(b)} chars, so they may not be the "
        f"same reply and this comparison is not like-for-like")
    assert len(w) > len(b), f"{cli}: the blind capture is no longer short — retire this entry"


def test_nothing_in_the_suite_fails_on_a_cut_reply_which_is_the_whole_point(rig, capsys):
    """The other half, and the half that makes it a finding rather than a curiosity: the gate is
    GREEN while half the answer is missing. If a completeness check ever lands, this fails and says
    so."""
    assert BLIND_CAPTURE_TRUNCATION, (
        "the truncation record is empty. If the blind capture now records whole replies, prove it "
        "by deleting this test too — emptying the map only makes the test above skip")
    for cli in sorted(BLIND_CAPTURE_TRUNCATION):
        results = _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
        failing = sorted(k for k, (ok, _l) in results.items() if not ok)
        assert not failing, (
            f"{cli}: {failing} now fail in the shipped blind configuration. If one of them is a "
            f"completeness check, this record is the defect it caught — move it to a closed record "
            f"with the count. Until then a green suite over a half-recorded reply is the finding.")


@pytest.mark.parametrize("cli", sorted(UNSEEN_SWEEP))
def test_the_eight_corpus_sweep_still_finds_exactly_what_it_found(rig, capsys, cli):
    """THE RECORDER, made repeatable — which is what the card asks for before the detector is
    touched. The sweep runs against the durable conversation the gate reads, in the shipped blind
    configuration, and every candidate it surfaces must be one this record has already read.

    A NEW CANDIDATE FAILS HERE. That is the point: the previous state of this item was two entries
    from one sweep, and nothing could tell whether a third had appeared."""
    recorded = UNSEEN_SWEEP[cli]
    lines = []
    real = rig.is_tool_or_code_row
    rig.is_tool_or_code_row = lambda ln: (lines.append(ln), real(ln))[1]
    try:
        _replay_checks(rig, cli, every=1, phase=0, capsys=capsys)
    finally:
        rig.is_tool_or_code_row = real

    assert lines, "the gate scanned no markdown at all — this test measured nothing"
    candidates = sorted({ln.strip() for ln in lines
                         if UNSEEN_SWEEP_PATTERN.search(ln) and not real(ln)})
    unmatched = [c for c in candidates
                 if not any(cite in c for cite, _v in recorded)]
    assert not unmatched, (
        f"{cli}: the sweep surfaced a row this record has not read:\n  "
        + "\n  ".join(repr(u[:118]) for u in unmatched)
        + "\nRead it in context and add it as `leak` or `prose`; a leak also belongs in "
          "STREAM_OWNERSHIP_UNSEEN.")
    for cite, verdict in recorded:
        hit = [c for c in candidates if cite in c]
        assert hit, (
            f"{cli}: {cite!r} is no longer in the durable conversation. If a leak went away, "
            f"retire it here and in STREAM_OWNERSHIP_UNSEEN; if prose changed shape, re-read it")
        if verdict == "leak":
            # THE CLI, not the row. STREAM_OWNERSHIP_UNSEEN names one cited row per (cli, check);
            # this sweep enumerates every row it found on that CLI, and after the code axis was
            # added that is nine rows against two citations. Matching row-for-row would have
            # forced the citations to be duplicated or the code leaks to be dropped.
            assert any(cli == c for (c, _chk) in STREAM_OWNERSHIP_UNSEEN), (
                f"{cli}: {cite!r} is recorded as a leak here but {cli} has no entry in "
                f"STREAM_OWNERSHIP_UNSEEN, which is the record the non-waivable check is "
                f"measured against")


def test_the_sweep_found_leaks_on_two_CLIs_and_the_rest_are_the_models_own_words():
    """THE SHAPE OF THE RESULT, held as one statement so it cannot drift entry by entry.

    Named for CLIs rather than leaks since the code axis was added: it is nine leaked ROWS on two
    CLIs, and the previous name said "exactly two leaks" while asserting a list of CLIs. That read
    as a claim about the leak count and was wrong the moment the count changed."""
    verdicts = [(cli, v) for cli, rows in UNSEEN_SWEEP.items() for _c, v in rows]
    leaks = sorted({cli for cli, v in verdicts if v == "leak"})
    assert leaks == ["claude", "qwen"], (
        f"the sweep now records leaks on {leaks}. A third CLI is a finding, not an edit — and "
        f"removing one is a claim that its leak is fixed, which the pinned tests must agree with")
    assert set(UNSEEN_SWEEP) == set(_corpora()), (
        "the sweep does not cover every corpus, so 'eight-corpus measurement' is not what it is")
    assert all(v in ("leak", "prose") for _c, v in verdicts)
    assert len(verdicts) == 13, (
        f"{len(verdicts)} candidates recorded; the sweep read thirteen after qwen's five\n"
        f"code rows were FIXED. It was 18, and before that 17 by hand — the suite caught that.)")
    # FOUR leak ROWS now: two commands/results, and claude's two code rows. It was nine until
    # qwen's five-row numbered-source turn was fixed; the count moves when the product does.
    assert sum(1 for _c, v in verdicts if v == "leak") == 4
    # AND THE DENOMINATOR IS KNOWN SHORT. This sweep's rows are what the blind capture wrote, and
    # that capture drops half of a kimi reply. The link is asserted rather than left in prose
    # because the first version of this record claimed the leak set was "not a sampling artefact"
    # while a sampling stage sat upstream of it. Deleting the truncation record breaks the
    # correction too, which is the point.
    assert BLIND_CAPTURE_TRUNCATION, (
        "BLIND_CAPTURE_TRUNCATION is empty, so nothing bounds this sweep's coverage claim. If the "
        "blind capture now records whole replies, this record's denominator changed and the sweep "
        "must be re-run rather than re-read")


#: (text, routed) — what the turn rule must take and what it must never touch. The second block is
#: the reason the rule is not "every row starts with a number": with that as the whole test, the
#: first two of them were routed CODE, and a model's numbered list is the commonest shape there is.
NUMBERED_SOURCE_TURNS = (
    ("28\n40\n55\n56\n57 curses.wrapper(main)", True),      # qwen's leak, verbatim
    ("12 def main(scr):\n13     scr.clear()\n14     return 0", True),
    ("3 import random\n4 import curses", True),
    ("7 class Snake:\n8     pass", True),
    # REAL SOURCE, not the tidy three-row previews above. qwen's actual message is 34 numbered
    # rows and these shapes are what a word-count prose test called PROSE — two identifier words
    # each — which stopped the rule taking the very turn it exists for. Kept so the code-punctuation
    # clause has something that fails without it.
    ("22         stdscr.border()\n23         k = stdscr.getch()\n"
     "24         if k == ord('q'):\n25             break", True),
    # A PREVIEW WITH A COMMENT IN IT. A comment is words with no code punctuation, so it read as
    # prose and one prose row disqualified the whole turn — source files have comments.
    ("28 # set up the screen\n29 import curses\n30 def main(scr):", True),
    ("12 # helper\n13 def main(scr):\n14     scr.clear()", True),
    # ONE TURN PER ARM, and the arm guard below is what demanded them: the def-preview above also
    # carries `13 scr.clear()`, so the dotted-call arm covered it and `def name(` read as dead.
    ("4 @property\n5     pass", True),                      # decorator alone
    ("2 def main():\n3     pass", True),                    # def alone
    ("6 from os import path\n7     pass", True),            # from-import alone
    # --- must never be taken: PLAIN WORD LISTS -------------------------------------------
    ("1 first thing\n2 second thing\n3 third thing", False),
    ("13 people were in the room and they all agreed", False),
    ("1 import the module first\n2 run it", False),         # a keyword arm ate this one
    ("2 apples\n3 oranges", False),
    ("1 open snake_zq.py\n2 run it", False),
    ("13", False),                                          # claude's, and it stays open
    ("28\n40\n55\n56", False),                              # numbers with no source at all
    ("```\n28\n55 import os\n```", False),                  # the model's own fence
    ("Done — snake_zq.py (~50 lines).", False),
    # --- must never be taken: LISTS WHOSE ITEMS OPEN WITH PUNCTUATION --------------------
    #
    # THE CELL THE TABLE MISSED. Every "must never be taken" row above is a plain word list, and
    # an audit made the point that has now been made three times on this card: the panel's rows
    # exercise the clause that was last fixed. These eight are ordinary model answers and the
    # previous rule destroyed all of them — not the row, the WHOLE MESSAGE, because a qualifying
    # turn returns an empty conversation. Brackets, `=`, dots and `return` are punctuation before
    # they are syntax.
    ("1 (optional) install the extras\n2 run the tests\n3 ship it", False),
    ("1 [beta] enable the flag\n2 restart the service", False),
    ("1 {note} check the log\n2 then retry", False),
    ("1 run the tests\n2 (if they fail) check the log\n3 report back", False),
    ("1 open the config\n2 DEBUG = true\n3 restart", False),
    ("1 read the docs\n2 config.get(key) explains it\n3 done", False),
    ("1 press q\n2 return\n3 done", False),
    # --- must never be taken: A WALKTHROUGH WHERE ONE STEP *IS* THE LINE TO ADD ------------
    #
    # The arms were right about the row and the TURN rule was wrong: a qualifying turn returns an
    # empty conversation, so the prose steps went with the code row. Five of these six were
    # deleted whole. Two of them are not even source — `def main(scr) takes a screen` and
    # `class Foo: is it` are a model TALKING ABOUT code, and those arms did not require the row to
    # end the way the dotted-call arm did.
    ("1 open the file\n2 import random\n3 save it", False),
    ("1 open the file\n2 from os import path\n3 save it", False),
    ("1 look at the signature\n2 def main(scr) takes a screen\n3 then call it", False),
    ("1 find the base\n2 class Foo: is it\n3 subclass it", False),
    ("1 the entry point is\n2 curses.wrapper(main)\n3 run it", False),
    # THE SAME SHAPES AT FILE-LIKE NUMBERS, so each ARM is graded and not just the numbering.
    # Without these, tightening `def name(` and `class Name:` to end as definitions do was
    # unfalsifiable: the 1-based check rejected the lists above before the arms were consulted.
    ("12 look at the signature\n13 def main(scr) takes a screen\n14 then call it", False),
    ("20 find the base\n21 class Foo: is it\n22 subclass it", False),
    ("30 the entry point is\n31 curses.wrapper(main) runs it\n32 done", False),
    # --- must never be taken: A CONTINUATION LIST, which does not count from 1 ------------
    #
    # THE LAST CORNER, and the numbering could not reach it: a list that resumes at 3, or skips a
    # number, falls to the preview side and one source row took the whole turn. This was the only
    # cell where the rule still resolved an ambiguity toward DELETING. What separates them is the
    # OTHER rows — a preview has no prose in it.
    ("3 open the file\n4 import random\n5 save it", False),
    ("2 install the extras\n3 from os import path\n4 run it", False),
    ("1 open it\n2 import random\n4 save it", False),
    ("2 upgrade the client\n3 import random\n4 restart", False),
    ("4 check the log\n5 restart\n6 done", False),
    # AND THE CASE ONE_BASED_DISCRIMINATOR_COST SAYS WE GIVE UP: a preview of a file's first
    # lines. Every row is source and no row is prose, so only the 1-based check refuses it. It is
    # here so that check has something that fails when it is removed.
    ("1 import random\n2 import curses", False),
    # THE OTHER SIDE OF THE COMMENT FIX, and the reason `#` is anchored to the START of the
    # remainder. Counting `#` anywhere would make `see issue #42` non-prose, and this list — one
    # cited issue plus one source row — would be deleted whole: the continuation-list cell, closed
    # last commit, re-opened from the other side.
    ("2 see issue #42\n3 import random\n4 restart", False),
    ("28 # set up the screen\n29 # read the key", False),   # comments only, no source arm fires
    ('1 """quoted"""\n2 next step', False),
    # near-misses for the arms added above, so each is graded in both directions
    ("1 from the docs import the examples\n2 then run it", False),
    ("1 @mention someone in the issue\n2 wait for a reply", False),
)


@pytest.mark.parametrize("text,routed", NUMBERED_SOURCE_TURNS,
                         ids=[t.splitlines()[0][:18] for t, _r in NUMBERED_SOURCE_TURNS])
def test_the_numbered_source_turn_rule_takes_source_and_never_a_list(rig, text, routed):
    """THE FIRST FIX ON THIS ITEM, and the danger cases are half of it.

    The leak is TURN-shaped: `28` alone is a number, and five consecutive line numbers are a source
    preview. Row rules could not reach it and the row-level alternative was measured at 230 changed
    verdicts including grok's workspace picker. This claims whole turns instead.

    Every False row below is a shape my own first two versions deleted."""
    from chat_history import chain                                       # noqa: PLC0415
    out = chain.route_output(text)
    took = out.conversation == "" and out.counts.get(chain.CODE) == 1
    assert took is routed, (
        f"{text.splitlines()[0][:50]!r}: routed={took}, expected {routed}. Taking a numbered LIST "
        f"is deleting the model's answer; leaving a source preview is the leak this rule closed")


def test_every_numbered_source_arm_is_load_bearing(rig):
    """NO DEAD ARM, and no arm the table cannot see.

    An arm of this rule is a licence to delete a whole message, and the previous version had four
    that fired on ordinary punctuation — brackets, `=`, dots, `return` — none of which any panel
    row reached. Removing each arm in turn must change some outcome in NUMBERED_SOURCE_TURNS; an
    arm that changes nothing is either dead or ungraded, and this run has now found five of those
    by running reverts by hand.
    """
    from chat_history import chain                                       # noqa: PLC0415
    arms = chain._SOURCE_ARMS
    assert len(arms) >= 5, f"only {len(arms)} arms — too few to be a rule anybody reviews"
    real = chain._SOURCE_AFTER_NUMBER
    idle = []
    try:
        for i, (name, _pattern) in enumerate(arms):
            rest = [p for j, (_n, p) in enumerate(arms) if j != i]
            chain._SOURCE_AFTER_NUMBER = re.compile(
                r"^\s*\d{1,4}\s+(?:" + r"|".join(rest) + r")") if rest else re.compile(r"(?!)")
            # BOTH conditions. `counts[CODE] == 1` alone is satisfied by ROW-level routing —
            # `8     pass` is a two-space numbered row and the old rule claims it — so a turn the
            # arm no longer takes still looked taken, and `class Name:` read as a dead arm when it
            # is not. The turn rule is the one that empties the conversation.
            moved = [t for t, want in NUMBERED_SOURCE_TURNS
                     if (chain.route_output(t).conversation == ""
                         and chain.route_output(t).counts.get(chain.CODE) == 1) is not want]
            if not moved:
                idle.append(name)
    finally:
        chain._SOURCE_AFTER_NUMBER = real
    assert chain._SOURCE_AFTER_NUMBER is real, "the arm set was not restored"
    assert not idle, (
        f"arms nothing in NUMBERED_SOURCE_TURNS depends on: {idle}. Each is a licence to delete a "
        f"whole message that no row exercises — give it a turn that needs it, or take it out")


def test_the_numbered_source_turn_rule_took_qwens_leak(rig, capsys):
    """END TO END, because the unit test above grades the predicate and not the product.

    qwen's five rows were in the durable conversation for the whole life of this record. They are
    the entry that was retired from UNSEEN_SWEEP, and this is what holds that retirement down."""
    lines = []
    real = rig.is_tool_or_code_row
    rig.is_tool_or_code_row = lambda ln: (lines.append(ln), real(ln))[1]
    try:
        results = _replay_checks(rig, "qwen", every=1, phase=0, capsys=capsys)
    finally:
        rig.is_tool_or_code_row = real
    assert lines, "the gate scanned no markdown — this test measured nothing"
    body = [ln.strip() for ln in lines]
    for row in ("28", "40", "55", "56", "57 curses.wrapper(main)"):
        assert row not in body, (
            f"{row!r} is back in qwen's durable conversation — the numbered-source-turn rule "
            f"stopped taking it, and UNSEEN_SWEEP's retired entry has to come back")
    assert results["the conversation carries no tool/code ROWS"][0], (
        "the non-waivable check is failing now, which is a different and worse state than the "
        "leak this rule closed")


def test_the_row_level_widening_is_re_derived_not_read(rig):
    """THE NUMBER THAT SIZED A DECISION, executed. It was hand-entered, read by nothing, and an
    audit could not reproduce it — which is exactly the state SCROLLBACK_WIRING_COST was in when
    its figures turned out wrong twice in three days.

    Both counts are derived here because they answer different questions: how many rows the
    relaxation newly TAKES from the conversation, and how many rows change owner at all."""
    from chat_history import chain                                       # noqa: PLC0415
    edge = chain._EDGE_CHARS
    one = re.compile(r"(?:^|[" + edge + r"])\s*\d{1,4}\s+\S")
    rows = []
    for cli in _corpora():
        blob = json.loads(gzip.open(_CORPUS / f"{cli}.corpus.json.gz", "rt",
                                    encoding="utf-8").read())

        def walk(o):
            if isinstance(o, str):
                rows.extend(o.splitlines())
            elif isinstance(o, dict):
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(blob)
    assert len(rows) > 15000, f"only {len(rows)} rows walked — the corpora did not load"

    real = chain._RULES
    relaxed = tuple((o, one if why == "numbered file listing" else rx) + (why,)
                    for o, rx, why in real)
    taken = changed = 0
    try:
        for row in rows:
            before = chain.classify_row(row)
            chain._RULES = relaxed
            after = chain.classify_row(row)
            chain._RULES = real
            if before != after:
                changed += 1
                if before == chain.ASSISTANT and after == chain.CODE:
                    taken += 1
    finally:
        chain._RULES = real
    assert chain._RULES is real, "the rule table was not restored"

    assert taken == ONE_SPACE_WIDENING["assistant_to_code"], (
        f"the relaxation takes {taken} rows out of the conversation, recorded "
        f"{ONE_SPACE_WIDENING['assistant_to_code']}")
    assert changed == ONE_SPACE_WIDENING["owner_changes_total"], (
        f"{changed} rows change owner, recorded {ONE_SPACE_WIDENING['owner_changes_total']}")
    numbered_one = {}
    for cli in _corpora():
        blob = json.loads(gzip.open(_CORPUS / f"{cli}.corpus.json.gz", "rt",
                                    encoding="utf-8").read())
        seen = []

        def collect(o):
            if isinstance(o, str):
                seen.extend(o.splitlines())
            elif isinstance(o, dict):
                for v in o.values():
                    collect(v)
            elif isinstance(o, list):
                for v in o:
                    collect(v)
        collect(blob)
        n = sum(1 for r in seen if re.match(r"^\s*1(?:\s|$)", r))
        if n:
            numbered_one[cli] = n
    assert numbered_one == ONE_BASED_DISCRIMINATOR_COST["rows_numbered_one_in_corpora"], (
        f"rows numbered `1` are now {numbered_one}, recorded "
        f"{ONE_BASED_DISCRIMINATOR_COST['rows_numbered_one_in_corpora']} — the 1-based "
        f"discriminator's cost changed with the corpora")

    assert changed > taken, (
        "the two counts are equal, so the tool->unknown rows an audit found are gone and one of "
        "these numbers no longer measures anything of its own")


def test_a_bare_run_command_is_the_models_instruction_on_four_CLIs(rig):
    """THE MEASURED CONSTRAINT ON FIXING CLAUDE'S LEAK, and the reason it is still not fixed.

    `• Run it:` / `python3 snake_zq.py` / `Controls: …` is how four of the eight CLIs end an
    answer. The row is a bare shell command on its own line and is indistinguishable BY SHAPE from
    the `rm -rf` row that IS a leak. So the obvious remedy — teach the detector to read command
    shape — deletes the model's instruction on half the supported CLIs.

    That was a stated risk with no evidence behind it for two passes. It has four instances now,
    and this is where a future command rule fails."""
    for row in BARE_COMMAND_PROSE:
        assert not rig.is_tool_or_code_row(row), (
            f"{row!r} is now claimed by the detector. Four CLIs put exactly this row in the "
            f"conversation as the model's own run instruction — see UNSEEN_SWEEP — so this "
            f"deletes model output on antigravity, codex, grok and kimi")
    carriers = sorted(cli for cli, rows in UNSEEN_SWEEP.items()
                      for cite, v in rows if v == "prose" and cite in BARE_COMMAND_PROSE)
    assert carriers == ["antigravity", "codex", "grok", "kimi"], (
        f"the bare-command instruction is now recorded on {carriers}. If a CLI stopped emitting "
        f"it the constraint is weaker and should be re-measured, not quietly narrowed")


def test_the_unseen_record_cannot_be_emptied_to_make_the_suite_green(rig):
    """THE ANTI-DELETION GUARD, and a revert is why it exists: emptying the record SKIPS the
    parametrized test above — pytest reports 3 passed, 1 skipped, and nothing is red. An empty
    collection satisfies every "for each entry" loop vacuously, which this run has now had to
    close four times in four different maps.

    Deleting the entry is a claim that the leak is gone. It is not gone; the assertion below is
    the same one the parametrized test makes, applied without going through the record."""
    assert STREAM_OWNERSHIP_UNSEEN, (
        "the unseen-defect record is empty. If the sentence-shaped leak is fixed, prove it by "
        "deleting this test too — emptying the map only makes the parametrized test skip")
    assert not rig.is_tool_or_code_row(
        "Failed to edit, 0 occurrences found for old_string in /tmp/x/snake.py. No edits made."), (
        "the detector now sees the sentence-shaped tool result, so the record above is stale "
        "whatever it says")


def test_the_unseen_record_is_complete_and_its_blindness_is_not_a_dead_check(rig):
    """The detector must be ALIVE on the shapes it was built for, or "blind to this one" is just
    "blind", and the entry would be recording nothing."""
    for key, rec in STREAM_OWNERSHIP_UNSEEN.items():
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec["measured"])
        for field in ("configuration", "leaked_row", "why_unseen", "belongs_to"):
            assert len(rec[field]) > 20, f"{key}: {field} is not a statement"
        assert key[1] in REQUIRED, f"{key}: not a non-waivable check, so this is the wrong record"
    # BOTH KEYS, because the vocabulary has two and a control that only exercises one would call a
    # detector alive after every content rule had been deleted — which is the direction this record
    # was corrected in. The last two carry no furniture at all.
    for row in ("  ⏺ Bash(ls -la /tmp)", "$ git status --porcelain",
                "  ⎿   14 -    snake = [(h, w)]",
                "Command executed successfully.", "diff --git a/snake.py b/snake.py"):
        assert rig.is_tool_or_code_row(row), (
            f"the detector no longer sees {row!r} — it is not blind to one shape, it is off, and "
            f"STREAM_OWNERSHIP_UNSEEN would be recording that instead")


#: HALF THE MEASURED SHAPE: rules keyed on RENDERED FURNITURE. Each pair is the same text with the
#: furniture and without it — seen, then unseen. A pair is the only way to show that the furniture
#: is what carried the row; a single seen row shows nothing about why.
_KEYED_ON_FURNITURE = (
    ("$ rm -f /tmp/ws/snake_zq.py && rm -rf /tmp/ws/__pycache__",
     "rm -f /tmp/ws/snake_zq.py && rm -rf /tmp/ws/__pycache__"),
    ("  ⏺ Bash(rm -rf /tmp/ws/__pycache__)",
     "Bash(rm -rf /tmp/ws/__pycache__)"),
    # qwen's ACTUAL leak, under a gutter qwen does not paint. This is the pair that settles what
    # the class is: the sentence is not beyond the detector's reach, it is simply unlisted.
    ("  ⎿ Failed to edit, 0 occurrences found for old_string in /tmp/x/snake.py. No edits made.",
     "Failed to edit, 0 occurrences found for old_string in /tmp/x/snake.py. No edits made."),
)

#: THE SECOND KEY: rows carrying no furniture ANYWHERE that are seen on their WORDS — a listed
#: phrase or token. Nine rows, seven distinct rules (`Wrote N lines` claims three of them). This
#: table is why the class is not "prefix-dependence": a row without furniture goes unseen only when
#: its words are unlisted too.
#:
#: THE TALLY ROW THAT USED TO BE HERE WAS A FALSE POSITIVE, PINNED AS HEALTH. `the change is
#: (+12 -3) snake_zq.py` is a sentence of model prose, and an audit drove it through the real
#: router: routed CODE, `conversation` empty, the line DELETED. It was never word-keyed either —
#: it is the third key below. It now sits in ``PROSE_THE_ROUTER_MUST_KEEP`` where it belongs, and
#: the rule that took it is anchored.
_KEYED_ON_WORDS = (
    "Command executed successfully.",
    "pre_tool_use hook fired for this turn",
    "Wrote 42 lines to /tmp/ws/snake_zq.py",
    "Listed 12 files in /tmp/ws",
    "Read 300 lines from snake_zq.py",
    "Ran a command to clean the cache",
    "diff --git a/snake_zq.py b/snake_zq.py",
    # `(ctrl+o to expand)` alone, NOT the `… +18 lines` form: the ellipsis is itself listed
    # furniture, so that row would have been carried by two keys and shown neither.
    "(ctrl+o to expand)",
    "(no output)",
)

#: THE THIRD KEY, and this file had no category for it until an audit supplied one: numeric and
#: sign SHAPE. No furniture, no listed word — a leading `+`/`-`, or digits in a column. Four rows,
#: three rules.
#:
#: IT IS THE ONE THAT MATTERS MOST, which is exactly why omitting it was worth a commit. Furniture
#: and words are both bounded by a vocabulary you can read off the rule table; shape rules have an
#: UNBOUNDED surface — they match on arrangement, so ordinary prose can wander into them. Both of
#: this run's content-destroying bugs are here: the `{2,}` bullet bound that ate three lines of a
#: model's answer, and the unanchored `(+1 -1)` tally that ate a whole sentence. A taxonomy that
#: says "furniture and words" points the next person away from the only unbounded surface.
_KEYED_ON_SHAPE = (
    "    12  snake_zq.py",
    "  14 -    snake = [(h, w)]",
    "+import curses",
    "-    direction = (1, 0)",
)

#: No key at all: the TORN form of claude's command, which is the row actually in the store. It is
#: unseen for the same reason the clean bare command is, which is what makes the tearing a second
#: defect rather than the cause.
_KEYED_ON_NOTHING = (
    "List1rmhef /tmp/ws/snake_zq.py && rm -rf /tmp/ws/__pycache__",
)


def _furniture_chars(rig):
    """Every glyph the RULE TABLE keys on, derived from the patterns themselves.

    IT USED TO READ TWO CONSTANTS — ``_EDGE_CHARS`` and ``_MARK`` — and claimed in this docstring
    that "a glyph that joins the rule table joins this check the same day". It did not. Rules carry
    glyph literals in neither constant, and an audit showed the guard admitting `→ Edit
    snake_zq.py`, `← Read snake_zq.py` and `a/old.py → b/new.py` as evidence that WORDS alone are a
    key, when an arrow is what carried all three. Derived from the patterns, the set gains
    ``·»–—…←→`` and those rows are rejected.

    ``rig`` is taken because the fixture is what puts the package on ``sys.path``."""
    assert rig is not None
    from chat_history import chain                                       # noqa: PLC0415
    chars = {ch for _owner, rx, _why in chain._RULES for ch in rx.pattern if ord(ch) > 127}
    assert len(chars) > 10, (
        f"only {len(chars)} non-ASCII characters across all of chain._RULES — the rule table no "
        f"longer carries its glyphs as literals and this derivation has stopped seeing them")
    return chars | {"$"}


def _without_its_words(row):
    """The row with every ASCII letter run replaced, digits and punctuation untouched.

    THE DISCRIMINATOR between the second key and the third, and the reason the tally row sat in the
    wrong table for a commit. A row carried by WORDS loses its verdict when the words go; a row
    carried by SHAPE keeps it, because the arrangement is still there. Asserting only "seen with no
    furniture" cannot tell the two apart, and it was that gap the false positive hid in."""
    return re.sub(r"[A-Za-z]+", "zqx", row)


@pytest.mark.parametrize("rendered,bare", _KEYED_ON_FURNITURE,
                         ids=[r[:18] for r, _b in _KEYED_ON_FURNITURE])
def test_some_rules_are_keyed_on_furniture_and_lose_the_row_without_it(rig, rendered, bare):
    """One key, graded as a pair. An audit found claude's leak and could not say whether the
    TEARING that mangled its text was the cause; measured, the same command uncorrupted and without
    a prompt is equally unseen, so tearing is a second defect that happens to strip furniture."""
    assert rig.is_tool_or_code_row(rendered), (
        f"{rendered[:50]!r} is no longer seen — the furniture rule this pair measures is gone")
    assert not rig.is_tool_or_code_row(bare), (
        f"{bare[:50]!r} is now seen without its furniture. If a rule learned to read this text, "
        f"re-measure both STREAM_OWNERSHIP_UNSEEN entries — qwen's is exactly this sentence")


@pytest.mark.parametrize("row", _KEYED_ON_WORDS, ids=[r[:18] for r in _KEYED_ON_WORDS])
def test_other_rules_are_keyed_on_words_and_need_no_furniture_at_all(rig, row):
    """THE CORRECTION, graded. This file recorded the class as PREFIX-DEPENDENCE — "anything that
    reaches the conversation without a rendered prefix is unseen, WHATEVER IT SAYS" — and an audit
    falsified it from the rule table it was describing. These rows carry no glyph, no gutter and no
    `$`, and every one of them is seen.

    THREE ASSERTIONS, and the first version had only one of them. "Seen" alone admits a row carried
    by a glyph, and "seen with no furniture" alone admits a row carried by SHAPE — which is exactly
    how a `(+12 -3)` false positive got in here and was asserted as evidence of health. A word row
    has to LOSE its verdict when its words go."""
    assert not (set(row) & _furniture_chars(rig)), (
        f"{row[:50]!r} carries rendered furniture, so it cannot show that WORDS alone are a key")
    assert rig.is_tool_or_code_row(row), (
        f"{row[:50]!r} is no longer seen. If the content rules were narrowed, the vocabulary just "
        f"lost entries and STREAM_OWNERSHIP_CLOSED's counts are stale")
    assert not rig.is_tool_or_code_row(_without_its_words(row)), (
        f"{row[:50]!r} is still seen as {_without_its_words(row)[:50]!r}, so its WORDS are not what "
        f"carried it — this row belongs in _KEYED_ON_SHAPE, and a shape rule matching prose is how "
        f"model output gets deleted")


@pytest.mark.parametrize("row", _KEYED_ON_SHAPE, ids=[r[:18] for r in _KEYED_ON_SHAPE])
def test_a_third_set_of_rules_is_keyed_on_numeric_and_sign_shape(rig, row):
    """THE THIRD KEY, which this record omitted for a commit while citing — twice — a bug that
    lives in it. Seen with no furniture and no listed word: replace every letter and the verdict
    survives, because the arrangement is what matched."""
    assert not (set(row) & _furniture_chars(rig)), (
        f"{row[:50]!r} carries furniture, so it cannot show that SHAPE alone is a key")
    assert rig.is_tool_or_code_row(row), f"{row[:50]!r} is no longer seen"
    assert rig.is_tool_or_code_row(_without_its_words(row)), (
        f"{row[:50]!r} stopped being seen as {_without_its_words(row)[:50]!r}, so a WORD carried "
        f"it and this row is in the wrong table")


@pytest.mark.parametrize("row", _KEYED_ON_NOTHING, ids=[r[:18] for r in _KEYED_ON_NOTHING])
def test_the_torn_row_is_unseen_on_both_keys(rig, row):
    assert not rig.is_tool_or_code_row(row), (
        f"{row[:50]!r} is now seen — claude's STREAM_OWNERSHIP_UNSEEN entry is stale")


def test_the_class_is_a_vocabulary_with_three_live_keys_and_not_fewer(rig):
    """THE CLASS STATEMENT, made checkable — because the first one was a sentence over four
    measurements that reached past them, and the second was a taxonomy one category short.

    All three keys must be non-empty AND live. Deleting a table would leave its parametrized test
    collecting nothing and the suite green, which is the vacuity this run has now closed six times;
    and a key that is present but no longer fires would let a two-key statement be written back in
    without anything objecting."""
    # PER TABLE, not `sizes >= (3, 5, 3)`. That tuple comparison is LEXICOGRAPHIC: shrinking the
    # shape table to one row gave (3, 9, 1), which is >= (3, 5, 3) because 9 > 5 settles it before
    # the third floor is ever read. Written as one line it looked like three floors and was one.
    # The revert that was supposed to prove this test is what found it — it passed.
    floors = {"furniture pairs": (len(_KEYED_ON_FURNITURE), 3),
              "word rows": (len(_KEYED_ON_WORDS), 5),
              "shape rows": (len(_KEYED_ON_SHAPE), 3)}
    short = {k: v for k, v in floors.items() if v[0] < v[1]}
    assert not short, (
        f"key tables below their floor (have, need): {short} — too few to show the vocabulary has "
        f"three keys")
    assert any(rig.is_tool_or_code_row(r) for r, _b in _KEYED_ON_FURNITURE), (
        "no furniture rule fires at all; the class is not what this record says")
    assert any(rig.is_tool_or_code_row(r) for r in _KEYED_ON_WORDS), (
        "NO word rule fires any more. The detector really would be prefix-dependent now, which is "
        "what this record used to claim and was corrected for — re-measure the whole class")
    assert any(rig.is_tool_or_code_row(r) for r in _KEYED_ON_SHAPE), (
        "no shape rule fires. That is the unbounded surface, and both of this run's content-"
        "destroying bugs were in it — if it is really gone, the false-positive panels are stale")
    # The three keys must be DISTINCT, or the taxonomy is one category described twice.
    assert not (set(_KEYED_ON_WORDS) & set(_KEYED_ON_SHAPE))
    # And the leaks sit outside every key. This is the statement the two entries above rest on.
    for row in [b for _r, b in _KEYED_ON_FURNITURE] + list(_KEYED_ON_NOTHING):
        assert not rig.is_tool_or_code_row(row), f"{row[:40]!r} is seen; the class moved"


def test_the_unseen_record_names_every_cli_the_class_was_measured_on():
    """A record of a class that lists one CLI reads as a record of one CLI — which is how this one
    shipped, while the same blindness held for the other seven and one of them had `rm -rf` in its
    conversation. The sweep judged ten hits and kept two; both are named."""
    named = {cli for cli, _check in STREAM_OWNERSHIP_UNSEEN}
    assert named == {"qwen", "claude"}, (
        f"the record names {sorted(named)}. Adding a CLI needs a measurement; REMOVING one is a "
        f"claim that its leak is fixed, which the pinned tests above have to agree with")
    for cli, check in STREAM_OWNERSHIP_UNSEEN:
        assert cli in _corpora(), f"{cli} has no corpus, so nothing re-derives its entry"
        assert check in REQUIRED
