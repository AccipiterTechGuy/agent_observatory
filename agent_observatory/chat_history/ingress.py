"""chat_history/ingress.py — the ONE human-turn ingestion contract.

A human turn enters the archive through exactly two doors, and every stored user turn names
the door it came through:

  * ``observatory_sendbox`` — the Live Sessions composer / ``POST /api/pane/{addr}/send``.
    Recorded SYNCHRONOUSLY at ingress by the route itself, with the exact text the operator
    submitted and the real "when said" timestamp. A refused/failed send records nothing.
  * ``direct_terminal``    — anything typed straight into the pane's terminal (or written to
    the PTY by an engine), discovered later by the archive sweep's per-CLI parser or by a
    runtime-native durable event.

WHY THIS MODULE EXISTS. Between 2026-07-24 (``ddb5749``) and this card the sweep dropped every
parser-discovered user block — "SINGLE-SOURCE user turns", chosen to make the CLI-echo/dedup
bug class structurally impossible. It did that, and it also silently deleted half the
conversation: live evidence ``chat_20260802_153730_08eca863.md`` holds a codex talk whose two
opening prompts (``hi``, ``just testing tell a long story``) are simply absent. Worse, the loss
compounds — with no user turns the assistant position anchor degenerates to ``-1``, every
position-anchored store module refuses to fire (they gate on ``turn_pos >= 0``), and one
streamed reply lands as ten growing prefix sections. Restoring the second door is therefore
not an enhancement; it is what makes the assistant side correct too.

The echo bug class is handled where it was always handleable — by IDENTITY, not by amputation:

  * the per-CLI parsers already separate a SUBMITTED prompt from the composer box (claude's
    rule-delimited box, codex's ``›`` placeholder, antigravity's both-sides-border test,
    grok/hermes/qwen/opencode chrome filters). That is the CLI-aware half.
  * ``is_human_turn`` below is the SHARED second gate: a block that is entirely CLI furniture
    — box chrome, a bare prompt glyph, tool/result gutters, status frames, a diff/code echo, a
    printed shell command — is not a person talking, whatever marker the parser hung on it.
  * ordinal reconciliation in ``chat_history.store.sync_messages`` decides SAMENESS: a user
    turn's identity is its POSITION in the pane's turn sequence, never its text hash. That is
    what lets the same sentence be two real turns while a re-rendered echo of one turn stays
    one turn.

Pure policy: no I/O, no imports from the store (the store imports this), stdlib only.
"""
from __future__ import annotations

import re

#: The Live Sessions composer / ``POST /api/pane/{addr}/send``.
SENDBOX = "observatory_sendbox"
#: Typed straight into the terminal; detected from the screen or a runtime-native event.
DIRECT = "direct_terminal"
#: Every source a stored user turn may name, in contract order.
SOURCES = (SENDBOX, DIRECT)

#: What a user section written before this card carries: no marker at all. Readers must treat
#: it as "provenance unknown" and never as one of the two real sources.
UNKNOWN = ""

# A provenance marker is emitted into the section heading as ``[<source>]`` and must therefore
# stay a bare, single-token identifier — the heading parser (store._SECTION_RE) anchors on that
# shape, so a source carrying spaces/brackets would silently break every stored heading.
_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]*$")
assert all(_TOKEN_RE.match(s) for s in SOURCES)


def normalize(source, *, default: str = DIRECT) -> str:
    """The canonical source string for ``source`` — always one of ``SOURCES``.

    Anything unrecognised (None, "", a typo, a legacy boolean-ish value) resolves to
    ``default``. Refusing to invent a third source is the point: the durable file may only ever
    carry a value a reader can interpret, and "we do not know how this arrived" is spelled
    ``direct_terminal`` — the door that needs no cooperation from the writer.
    """
    s = str(source or "").strip().lower()
    return s if s in SOURCES else default


def is_sendbox(source) -> bool:
    """True only for the send-box door (the strict test the frontmatter stamp keys on)."""
    return str(source or "").strip().lower() == SENDBOX


#: How many sweeps a terminal-side candidate must survive before it is written, PER CLI.
#:
#: The cost and the benefit are both real, and which dominates is a property of the CLI's parser,
#: not of the store. Measured with ``scripts/cli_shape_rig.py`` over each runtime's own live
#: corpus:
#:
#:   * a parser that emits ZERO tears across its corpus needs no confirmation at all — waiting
#:     only loses turns. opencode is the proven case: 24 live screens, 0 tears, 0 polluted
#:     blocks, and with confirmation at 1 its replay stores all six protocol turns including the
#:     repeated "hi" as two turns, one per door. At 2 it silently drops the ones that were on
#:     screen for only one sampled frame.
#:   * a parser that does emit tears needs the second sighting, because persistence is what
#:     separates a submitted prompt from a one-frame repaint artifact. claude is that case.
#:
#: DEFAULT 2 — the safe direction. A CLI earns 1 by showing a tear-free corpus, the same way a
#: CLI earns a ``STORES`` row: one runtime, one row, its own evidence.
CONFIRM_SWEEPS = {
    # cli_corpus/opencode: 24 screens, 0 tears, 0 polluted, 0 suppressed.
    #
    # THE EVIDENCE BEHIND THIS EXCEPTION IS ABOUT TEARS, AND IT DOES NOT COVER THE DRAFT.
    # ``direct_armed`` records a second blocker of a different kind — an unsubmitted draft becomes
    # a turn — and it was live-measured on THIS runtime, which is also the only one whose
    # threshold is lowered to 1. At 1, ``seen >= 1`` is satisfied by the first sweep, so opencode
    # has no persistence requirement at all: a draft is written the first time a sweep sees it.
    #
    # RAISING IT TO 2 WOULD NOT BE A FIX, and it is worth saying why rather than doing it. A draft
    # is unchanged by definition, so it satisfies any persistence threshold — the requirement
    # delays the fabrication, it does not prevent it. The archive sweep runs every
    # ``CHAT_HISTORY_ARCHIVE_INTERVAL_S`` (8 s), and in the live evidence the draft sat 8 s before
    # the operator pressed Enter: at 1 the draft is fabricated for certain, at 2 it becomes a race
    # between the second sweep and the submission. Turning a certainty into a race and calling it
    # a defence is the same "it was attempted" reasoning this card keeps correcting, so the
    # threshold is left where its own evidence put it and the exposure is named instead.
    #
    # WHEN TO REVISIT: that 24-screen corpus is one of the five being re-collected (the new
    # capture is 20 screens), so the tear evidence justifying this exception is about to move.
    # Re-measure the exception then, with the new corpus, rather than on this comment.
    "opencode": 1,
}
DEFAULT_CONFIRM_SWEEPS = 2


def confirm_sweeps(runtime) -> int:
    """Sweeps a terminal-side candidate must survive for this runtime (see ``CONFIRM_SWEEPS``)."""
    return CONFIRM_SWEEPS.get(str(runtime or "").strip().lower(), DEFAULT_CONFIRM_SWEEPS)


def direct_armed(runtime) -> bool:
    """True when the DIRECT-TERMINAL door is armed for this runtime.

    ARMED PER CLI, BY EVIDENCE — the same "one CLI, one row, one card" discipline the per-CLI
    store modules follow, and for the same reason. The mechanism below this flag is complete and
    proven (``scripts/simulate_ingress_both_sides.py``: all nine runtimes, fifteen properties
    each, with this lane armed at the production configuration so its defences are exercised
    exactly where production exercises them), but a scripted screen is a CLEAN screen, and a
    live pane at production geometry is not. Live claude at 122x43 (``scripts/validate_ingress_live.py``, 2026-08-02) settles the
    question: its parser emits `❯ user` blocks for mid-repaint TEARS of the model's own reply
    — ``liked.EHeBdid check. It was.``, ``out-of-dateScharts,cforetwenty-eightoyears`` — and the
    genuine turns come through perfectly beside them. Persistence across sweeps and the
    assistant-echo test each removed most of it; neither removed all of it, and the residue is
    the model's words attributed to the operator. That is worse than the missing turn this card
    exists to fix: silently wrong beats visibly absent only in the wrong direction.

    So the door stays SHUT until a CLI's own parser stops handing the store torn frames — a
    per-CLI parser fix with its own live evidence, exactly like every ``STORES`` row. Nothing
    else here is gated: the send-box door, provenance, the ordinal reconciliation, the human-turn
    gate and the exactly-once assistant storage are all live and unconditional.

    "SHUT" IS THE ORIGINAL CLAIM AND IT IS NO LONGER TRUE OF THE DEFAULT, which is worth knowing
    before reading the paragraph above as a safety argument. ``config.DEFAULT_DIRECT_TERMINAL_KINDS``
    arms SIX runtimes out of the box — opencode, kimi, qwen, grok, hermes, antigravity — and only
    claude and codex are shut. The tear evidence above is claude's; the six were armed on their
    own evidence, and the sentence describing the door as shut was never updated.

    THAT MATTERS BECAUSE OF A SECOND BLOCKER THE PARAGRAPH ABOVE DOES NOT NAME, and it is live in
    the default configuration for those six: AN UNSUBMITTED DRAFT BECOMES A TURN. Measured on a
    live opencode pane 2026-08-04 (chat_20260804_145325_72528b15.md) — the same text eight seconds
    apart, the seq-less one FIRST:

        ## 14:54:10  - user [direct_terminal]     reply with only the token PC7781XX   <- DRAFT
        ## 14:54:18  - user [direct_terminal#5]   reply with only the token PC7781XX   <- the send

    The operator typed, the text sat in the composer, the sweep saw it, found no ledger turn for
    it — correctly, nothing had been submitted — and wrote it. ``_DIRECT_CONFIRM_SWEEPS`` does not
    prevent this and cannot: it requires a candidate to PERSIST across consecutive sweeps, and a
    draft persists by definition. The confirmation mechanism is what qualifies the draft.

    This is invariant 3 and the first non-waivable category: a turn the operator never sent,
    attributed to them, in the durable record. It is not fixable by ownership rules — the ledger
    has never seen the text and may never — so the fix is Phase 4.1's, and until it lands
    ``direct_armed`` returning True for a runtime means accepting this exposure for it. Recorded
    here rather than only in the coverage table because THIS is where the decision is made, and a
    reader arming a new runtime on the strength of "the tears are fixed" would be arming the
    wrong thing.

    Operators (and the harnesses) arm it with ``OBSERVATORY_CHAT_DIRECT_TERMINAL_KINDS``, a
    comma-separated list of agent kinds — or ``*`` for all.
    """
    from observatory import config
    kinds = getattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ()) or ()
    if "*" in kinds:
        return True
    return str(runtime or "").strip().lower() in {str(k).strip().lower() for k in kinds}


# --- the shared "is this a person talking?" gate -------------------------------------------
#
# Every predicate below convicts on STRUCTURE, never on wording, and a block is rejected only
# when EVERY one of its non-blank lines is furniture. A human message that quotes a diff, pastes
# a stack trace or writes "> like this" keeps at least one ordinary line and always survives —
# losing a real turn is the worse failure, so the gate is deliberately asymmetric.

# The pending-input BOX every modern agent CLI draws at the bottom of its screen. Same shapes
# ``chat_history.store._is_chrome`` drops from a block's interior; repeated here so the gate is
# self-contained (the store's copy runs earlier, on the raw marker stream).
_BOX_FRAME_RE = re.compile(r"^[╭╮╰╯├┤┌┐└┘┏┓┗┛╔╗╚╝][─━═\-\s╭╮╰╯├┤┌┐└┘┏┓┗┛╔╗╚╝]*$")
_BOX_INPUT_RE = re.compile(r"^[│┃|]\s*[>❯＞›]\s")
# A horizontal rule — claude frames its composer with these rather than verticals.
_RULE_RE = re.compile(r"^[─━═]{5,}[^\n]*$")
# A prompt glyph with NOTHING after it: the idle composer, never a message.
_BARE_PROMPT_RE = re.compile(r"^[❯＞>›»◆✦✨‡]+\s*$")
# The shared marker stream's tool/result rows, and the gutter connectors CLIs draw under a
# tool call (``⎿  Read 40 lines``, ``└ done``, ``↳ Interacted with background terminal``).
_TOOL_RE = re.compile(r"^\[(?:tool|result):")
_GUTTER_RE = re.compile(r"^[└⎿⌐↳├]\s")
# Live status / spinner / cost-meter frames.
_STATUS_RE = re.compile(
    r"^[✻⊛✱✽✢✶✷✸✹✺✣∗*•·]\s"
    r"|^[⠀-⣿]"
    r"|Actualizing…|Crunched for|esc to interrupt|ctrl\+c to interrupt"
    r"|·\s*↓\s*[\d.,]+\s*[kKmM]?\s*tokens?"
    r"|^(?:Working|Thinking|Reading|Running|Writing|Editing|Listing|Searching|Fetching"
    r"|Creating|Updating)\b.*…\s*$",
    re.IGNORECASE,
)
# A code / diff echo: unified-diff furniture, or the numbered file body CLIs print when they
# write a file (codex's ``12 +code``, opencode's ``1 import os``).
_DIFF_RE = re.compile(
    r"^(?:diff --git |index [0-9a-f]{6,}|@@[^@]*@@|\+\+\+ |--- |[+-]{3} )"
    r"|^\s*\d+\s*[+-]\s"
    r"|^\s*\d+\s+[|│]\s")
# A shell command a tool printed rather than a person typing one.
_SHELL_ECHO_RE = re.compile(r"^\s*[$#>]\s*(?:sudo\s+)?(?:cd|ls|cat|git|npm|pip|python|bash|sh)\b")

#: Per-CLI furniture the SHARED rules above cannot know about — the composer/placeholder glyph
#: each runtime paints, keyed by the runtime the sweep is parsing. One row per CLI, reached by
#: ``.get(runtime, ())`` only: there is no ``if runtime == …`` branch in the gate itself, so a
#: new CLI is one row and can never alter another CLI's classification.
_CLI_FURNITURE = {
    # codex's input box uses U+203A (`› create a snake game`) for BOTH the greyed placeholder
    # suggestion and the in-progress echo; `❯` is its SUBMITTED marker.
    "codex": (re.compile(r"^›\s"),),
    # claude frames the composer with rules; a stray rule row can ride a torn capture.
    "claude": (_RULE_RE,),
    # antigravity/grok/hermes/qwen paint `> ` composer rows; a bare one is already covered, and
    # a filled one is excluded by their parsers — this catches the torn `>` + spaces remnant.
    "antigravity": (re.compile(r"^>\s*$"),),
    "grok": (re.compile(r"^[❯>]\s*$"), re.compile(r"^╭|^╰")),
    "hermes": (re.compile(r"^[‡\s]*[›❯]\s*$"),),
    "qwen": (re.compile(r"^[>❯]\s*$"),),
    "kimi": (re.compile(r"^[✦✨]\s*$"),),
    # opencode draws its todo PANEL — and its composer — inside the same `┃` gutter a typed
    # message lives in. A REAL opencode user row has the gutter stripped and never keeps a
    # prompt glyph, so a surviving leading `> `/`❯ ` IS the input box (proven by the simulator:
    # its parser promotes an unsent `  ┃  > draft` row to a user turn). Only a block whose every
    # line wears the glyph is rejected, so a message that merely QUOTES one still survives.
    "opencode": (re.compile(r"^#\s*Todos?\s*$", re.IGNORECASE),
                 re.compile(r"^\[[\s✓✔✗x•·\-]\]\s+\S"),
                 re.compile(r"^[>❯›]\s")),
}

_SHARED_FURNITURE = (_BOX_FRAME_RE, _BOX_INPUT_RE, _RULE_RE, _BARE_PROMPT_RE, _TOOL_RE,
                     _GUTTER_RE, _STATUS_RE, _DIFF_RE, _SHELL_ECHO_RE)


def _is_furniture(line: str, extra: tuple) -> bool:
    """True when ONE line is CLI furniture rather than something a person wrote."""
    return any(rx.search(line) if rx is _STATUS_RE else rx.match(line)
               for rx in _SHARED_FURNITURE + extra)


def is_human_turn(text, *, runtime=None) -> bool:
    """True when ``text`` — one parsed ``❯ user`` block — is plausibly a person's message.

    CLI-aware: ``runtime`` selects that CLI's furniture patterns on top of the shared ones (see
    ``_CLI_FURNITURE``). Conservative by construction — a block survives as soon as ONE of its
    non-blank lines is not furniture, so tool output, a status panel, a printed command, a
    code/diff echo and composer chrome are rejected only when that is ALL the block contains,
    and a genuine message that quotes any of them is never lost.
    """
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    extra = _CLI_FURNITURE.get(str(runtime or "").strip().lower(), ())
    return any(not _is_furniture(ln, extra) for ln in lines)
