"""Which vendor session file belongs to which pty session — the DECISION, not the I/O.

The operator's 2026-08-07 amendment makes vendor JSONL the primary source for claude, kimi, qwen
and grok, and is explicit that a vendor file is *evidence about* a session, not a definition of
one: nothing may be consumed until the mapping from OUR pty session to the vendor's file is
demonstrated, with a failure mode when it is ambiguous.

WHY THIS MODULE IS PURE. The files live outside the repo, under `~/.claude`, `~/.kimi` and their
siblings, so a test cannot depend on them. Reading them is the caller's job; deciding is this
module's, and the decision is what can be graded. Every figure quoted below was measured on this
box and is written up in ``docs/todo/VENDOR_JSONL_BINDING_MEASUREMENT.md``.

WHAT THE MEASUREMENT RULED OUT, so nobody re-proposes it:

  * `cwd` CANNOT BIND. 112 of 245 claude project directories hold more than one real session, the
    busiest holds 30. This worktree is one of them — the coder's session and the auditor's, side
    by side, both live.
  * NOTHING NAMES A PTY. Across claude, kimi, qwen and grok, no record carries a tty, pty, pane,
    pid, terminal or device field. The vendor's own `sessionId` has no relation to a ptyd session.
  * SO THE PROMPT IS THE ONLY DISCRIMINATOR LEFT, and raw it is a bad one: it collides for 79% of
    sessions. Almost all of that is OUR OWN BOILERPLATE — the commonest colliding "prompt" is a
    `<local-command-caveat>` wrapper, 255 of them. Dropped, first-prompt collisions fall to ~13%
    and the full sequence to ~5%.

THREE OUTCOMES, AND THE THIRD IS THE ONE THAT MATTERS. `AMBIGUOUS` and `UNBINDABLE` are different
failures and a binder that conflates them will guess:

  * BOUND       exactly one candidate matches the ledger.
  * AMBIGUOUS   more than one does. ~5% of sessions overall, ~20% in the crowded directories, and
                the residue is this system's own traffic — `hi` alone collides 17 times because it
                is the corpus protocol's opening, sent to every CLI by design.
  * UNBINDABLE  nothing matches, or the candidate has NO usable key at all. The keyless case is
                real: ~8% of claude sessions contain nothing but wrappers, and 187 files in the
                tree are metadata sidecars with no prompts whatsoever. Matching those on our own
                boilerplate is how a binder attaches the wrong file with confidence, which is worse
                than admitting it cannot tell.

`Binding.corroboration` is a SECOND, INDEPENDENT axis, not a shade of the status. AMBIGUOUS is the
designed common case here, so what an operator needs to know is whether anything is left to try —
and "you passed no corroboration" and "I applied yours and it did not separate them" are opposite
answers that once shared a sentence. See ``_CORROBORATION_STATES``.

CORROBORATION IS CONSULTED ONLY AT A TIE, never to override a decision the prompts already made.
A unique full match binds without it; a tie — full or prefix — is where the prompt evidence is
spent and this is the one signal left.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

BOUND = "bound"
AMBIGUOUS = "ambiguous"
UNBINDABLE = "unbindable"

#: WHAT CORROBORATION CONTRIBUTED. Both tie paths consult it — the full-match tie and the
#: prefix-only one — and its outcomes are not interchangeable: "you did not corroborate" is a caller bug with an obvious next
#: step, while "I applied your corroboration and it did not separate them" is a genuine tie with
#: nothing left to pass. The first version returned a byte-identical `Binding` for FOUR different
#: caller situations — including telling a caller that had just supplied corroboration to supply
#: corroboration — so this is a field and not merely prose in ``reason``. A consumer branching on
#: an error should never have to match on a sentence.
NOT_CONSULTED = "not-consulted"
NOT_SUPPLIED = "not-supplied"
VOUCHED_NONE = "vouched-none"
VOUCHED_ONE = "vouched-one"
VOUCHED_MANY = "vouched-many"

#: Enumerated so a test can walk them and prove each is reachable, rather than trusting that five
#: constants mean five behaviours.
_CORROBORATION_STATES = (
    (NOT_CONSULTED, "the decision never reached a tie; prompts alone settled it"),
    (NOT_SUPPLIED, "no corroboration was passed; computing it is the next thing to try"),
    (VOUCHED_NONE, "corroboration was passed and vouched for none of the candidates"),
    (VOUCHED_ONE, "corroboration was passed and singled exactly one out"),
    (VOUCHED_MANY, "corroboration was passed and did not separate them"),
)

_PREFIX_SHAPE = ("{n} candidate(s) match only as a PREFIX and are shorter than the ledger. That is "
                 "what a live session looks like and also what a stale stub looks like")

_TIE_SHAPE = ("{n} sessions share this prompt sequence in full; the corpus protocol opens every "
              "session the same way, so this is expected traffic rather than a rare case")


def _names(value, what):
    """Reject a bare ``str`` where a sequence of names is meant.

    Every collection this module takes is an iterable of strings, and a bare `str` is a perfectly
    good iterable of one-character strings — so it does not raise, it silently means something
    else. `corroborated="stub-a"` became the character set {s,t,u,b,-,a}, and against a candidate
    named `a` that returned `BOUND session='a'` on a session nobody had vouched for: a confident
    wrong bind, this module's worst failure class, from a plausible caller typo.

    Guarded here for ALL THREE arguments rather than at the one call site the audit found, because
    `sends="hi"` keys on ['h','i'] and `{"a": "hi"}` matches it exactly — same bug, same silence,
    and that one ends in BOUND too.
    """
    if isinstance(value, str):
        raise TypeError(
            f"{what} must be a sequence of strings, not a bare str: {value!r} would iterate as "
            f"{len(value)} single characters and match on letters")
    return value


def _narrow(cands, corroborated, shape):
    """Apply corroboration to a set of candidates the prompts could not separate.

    SHARED BY BOTH TIE PATHS ON PURPOSE. The prefix path had this and the full-match path did not,
    which ran the module's own precedence backwards: two one-prompt stubs with one vouched BOUND,
    while two complete matches with one vouched were REFUSED — weaker evidence deciding where
    stronger evidence gave up. One function so the asymmetry cannot come back by copy-paste.
    """
    if corroborated is None:
        return Binding(AMBIGUOUS, candidates=tuple(cands), corroboration=NOT_SUPPLIED,
                       reason=f"{shape}; pass `corroborated` — sessions whose file was written "
                              f"inside this pane's lifetime — to separate them")
    # `None` means the caller never looked; an EMPTY collection means it looked and found nothing.
    # Those are different facts and an earlier `corroborated or ()` erased the difference.
    vouched = sorted(set(cands) & set(corroborated))
    if len(vouched) == 1:
        return Binding(BOUND, session=vouched[0], candidates=tuple(vouched),
                       corroboration=VOUCHED_ONE)
    if not vouched:
        # Deliberately still AMBIGUOUS, not UNBINDABLE. Corroboration is an mtime heuristic the
        # CALLER computed; the prompt match is this module's own evidence. Letting the weaker
        # signal produce a TERMINAL verdict inverts the precedence that makes a full match beat a
        # corroborated stub. Note this argument is about terminal verdicts only — it never covered
        # the tie above, where the prompt evidence is exhausted and the outcome is a BOUND.
        return Binding(AMBIGUOUS, candidates=tuple(cands), corroboration=VOUCHED_NONE,
                       reason=f"{shape}, and the corroboration passed vouches for none of them — "
                              f"by that evidence every candidate is stale, so the live session's "
                              f"file is probably not among them at all")
    return Binding(AMBIGUOUS, candidates=tuple(cands), corroboration=VOUCHED_MANY,
                   reason=f"{shape}, and the corroboration passed vouches for {len(vouched)} of "
                          f"them. It was applied and did not separate them, so there is nothing "
                          f"further to pass: this is a genuine tie, not a missing argument")

#: OUR OWN boilerplate. THIS SYSTEM emits these into whatever CLI it drives, so they are genuinely
#: shared — and that is exactly why one shared list half-worked: it was this set and nothing
#: vendor-specific. Measured on this box, over prompts that OPEN with a tag: 3875 of 3875 claude
#: openers and 339 of 858 grok openers are ours.
_OURS = (r"local-command-caveat|local-command-stdout|command-name|command-message|command-args"
         r"|system-reminder|task-notification|user-prompt-submit-hook|notification")


def _opens_with(alternation):
    return re.compile(r"\s*<(?:" + alternation + r")\b")


@dataclass(frozen=True)
class Boilerplate:
    """What to strip from one CLI's recorded prompts — and DROP is not the only verb.

    ``drop``   the prompt is not the user's words at all; remove it.
    ``unwrap`` the tag sits AROUND the user's own words; strip it and KEEP the inside.
    ``strip``  a fragment sits BESIDE the user's own words; remove the fragment, keep the rest.

    THE SECOND VERB IS THE WHOLE POINT. A drop-only table cannot express grok, whose commonest
    opener is ``<user_query>`` — 388 of 858, wrapping the text the user actually typed, 388 of 388
    parsing cleanly. Dropping those deletes 388 real prompts; unwrapping recovers them, and the
    recovered text is what the input ledger recorded us sending. Without it grok cannot bind at
    all, because its stored prompts are not equal to our sends.

    THE THIRD ARRIVED WITH CODEX AND IS NOT THE SECOND. ``<image>\\n</image>`` is a marker codex
    puts BEFORE, and sometimes after, text the operator typed — 182 prompts. It wraps nothing, so
    ``unwrap`` cannot express it, and it is not the whole prompt, so ``drop`` deletes real words.
    ``strip`` removes the fragment wherever it occurs and leaves the rest; a prompt that was
    NOTHING but the marker becomes empty and is dropped by the empty check, which is the right
    answer for an attachment with no text.

    An earlier version of this table was a single regex per CLI and it repeated, one level down,
    the bug it was written to fix: the kimi and grok entries were measured over TOOL OUTPUT rather
    than user prompts. Kimi's ``<system>`` matches ZERO of 211 kimi user prompts across both file
    formats — all 81 records that open with it are ``role: tool``. Grok's ``<workspace_result``
    and ``<task-id`` matched ZERO of 869 grok prompts; they occur only in tool_result records.
    """
    drop: object = None
    unwrap: object = None
    strip: object = None


#: PER CLI, MEASURED OVER USER PROMPTS ONLY — the unit the previous table got wrong.
#:      claude  8101 prompts, 3875 openers, all ours
#:      kimi     211 prompts,    1 opener  (`<notification>`, ours)
#:      qwen     220 prompts,    1 opener  (`<task-notification>`, ours)
#:      grok     869 prompts,  858 openers: user_query 388, system-reminder 339 (ours),
#:                                          user_info 99, image_files 32
#:
#: WHAT FILTERING IS WORTH, IN THE BINDER'S OWN UNIT — collisions inside ONE candidate directory,
#: because that is how ``bind`` is called. A global pool is not a unit this code ever sees.
#:
#:      cli      first-prompt    full sequence   directories holding >1 session
#:      claude    58% ->  8%       4% ->  4%     112 of 245
#:      kimi      58% -> 58%      15% -> 15%       4 of 7
#:      qwen      76% -> 76%      57% -> 57%       5 of 38   <- and worst in THIS worktree
#:
#: THE QWEN ROW READ `0% -> 0%, 0% -> 0%, 0 of 38, "never two in one directory, so bind() is never
#: asked"` AND ALL THREE CELLS WERE WRONG — the third found by measuring it rather than carrying it
#: over. The finding named the first-prompt and directory cells; the FULL-SEQUENCE cell was still
#: an unverified 0% underneath them, and correcting a table for unverified numbers while leaving
#: one in it is the same mistake one column across. It is 57%: 21 of those 37 sessions collide on
#: their WHOLE prompt sequence, not just their opener. Re-measured over the same corpus by session id rather than by file:
#: 5 of 38 directories hold more than one SESSION, and 28 of the 37 sessions in them share their
#: first prompt — 76%, not 0%. The inference under it was false, and false hardest here: this
#: worktree's own qwen directory holds SEVEN sessions and ALL SEVEN open with the same text, which
#: is exactly what a conveyor that opens every pane with one prompt produces.
#:
#: WHY IT READ AS ZERO, which is the part worth keeping: `-tmp-train-calibration-scratch` holds 73
#: sessions and NOT ONE of them has a user prompt at all. Any measure taken OVER PROMPTS sees
#: nothing in the largest multi-session directory on the box, so the row was dominated by a
#: directory that could not contribute to it. The four prompt-bearing multi-session directories are
#: where the 76% lives.
#:
#: WHAT IT DOES NOT MEAN. It does not undo the narrowing capability: 143 -> 7 is still a large
#: reduction and 33 of 38 directories are genuinely unambiguous. It does not produce a WRONG bind
#: either — the binder refuses on ambiguity, so this lands on AMBIGUOUS, the safe answer. What was
#: wrong was a measured row claiming qwen is trivially bindable, inside the table that is the
#: evidence base for the whole binding design.
#:      grok      35% -> 27%      15% -> 19%       5 of 65
#:
#: GLOBALLY — every session on the box pooled, which no caller does — the same measurements read
#: claude 79% -> 11%, kimi 58% -> 58%, qwen 83% -> 83%, grok 35% -> 48%.
#:
#: AN EARLIER VERSION OF THIS COMMENT MIXED THE TWO UNITS ACROSS ITS OWN ROWS and drew its
#: load-bearing conclusion from the global grok row: "grok gets worse, 35% -> 48%". In the unit the
#: binder actually uses, grok's first-prompt collisions go 35% -> 27% — BETTER, the opposite of
#: what that comment claimed. The full sequence does worsen, 15% -> 19%: filtering shortens
#: sequences, so more of them coincide. That is a real adverse effect of four points, not nineteen.
#:
#: THE REASONING UNDER IT SURVIVES, AT ITS PROPER SIZE. `<user_info>` carries `Workspace Path:`; of
#: 99 grok sessions opening with it, 75 first prompts are distinct as-is and only 52 once the path
#: is removed. Refusing that is right — it is `cwd`, which this module ruled out on its own
#: evidence — but it no longer has to excuse a regression, because under the binder's unit there
#: isn't one on the metric that motivated the filter.
#:
#: So: `unwrap` is CORRECTNESS for grok. `drop` is a collision heuristic that helps claude a lot,
#: helps grok's first prompt, costs grok four points on the full sequence, and does nothing at all
#: for kimi or qwen.
BOILERPLATE = {
    "claude": Boilerplate(drop=_opens_with(_OURS)),
    #: `<system>` opens 3 kimi USER prompts and 1,102 tool records. All three users are
    #: `<system>Previous context has been compacted. Here is the compaction output:</system>` —
    #: kimi re-injecting its own summary, not the user typing. Two of the three live in
    #: `context_1..3.jsonl`, the numbered continuation files that exist BECAUSE a compaction
    #: happened, and a sweep globbing only `context.jsonl` misses them: that is how a previous
    #: pass asserted "zero" here.
    "kimi": Boilerplate(drop=_opens_with(_OURS + r"|system")),
    "qwen": Boilerplate(drop=_opens_with(_OURS)),
    "grok": Boilerplate(drop=_opens_with(_OURS + r"|user_info|image_files"),
                        unwrap=re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.S)),
    #: CODEX, MEASURED OVER ALL 481 ROLLOUT FILES: 5,880 wire user prompts, 2,511 with a `<tag` or
    #: `#` head. It needs all three verbs, and getting any one of them wrong costs real prompts.
    #:
    #:   DROP — 993 injections codex writes into the `user` role itself, with no field marking them
    #:   as synthetic (grok had `synthetic_reason`; codex has nothing but the text head):
    #:       <environment_context>    413    <codex_internal_context>   16
    #:       # AGENTS.md instructions 286    <recommended_plugins>       6
    #:       <turn_aborted>           269    <subagent_notification>     3
    #:   `# AGENTS.md instructions for <path>` is the untagged one and it is the dangerous one: it
    #:   is the repo's AGENTS.md re-injected as a user turn, so every session in one repo opens
    #:   with BYTE-IDENTICAL text. Left in, it is a first-prompt collision generator for exactly
    #:   the sessions this system drives — and it is `cwd` smuggled in through a heading, which
    #:   step 1 ruled out on its own evidence.
    #:
    #:   UNWRAP — `# Context from my IDE setup:` … `## My request for Codex:` <the real request>,
    #:   1,331 prompts, the single commonest head in the corpus. This is grok's `<user_query>` in a
    #:   markdown heading: dropping it deletes 1,331 real prompts, and what unwrapping recovers is
    #:   the text an operator actually typed.
    #:
    #:   STRIP — `<image>…</image>`, 182 prompts, a marker beside the words rather than around them.
    #:
    #: WHAT IT IS WORTH, in the binder's own per-directory unit — except codex HAS no directory
    #: unit, because its sessions are partitioned by DATE, not by project (`FORMATS["codex"]`
    #: carries no `project_pattern`). The global pool is not a unit any caller uses, but for codex
    #: it is the only one there is, and it must be labelled as such rather than compared against
    #: the per-directory rows above:
    #:
    #:      cli       first prompt      full sequence     unit
    #:      codex     54% -> 21%         3% -> 10%        GLOBAL, 481 sessions, 479 keyed
    #:
    #: THE FULL SEQUENCE GETS WORSE, exactly as it does for grok, and for the same reason: dropping
    #: injections shortens sequences, so more of them coincide. Three points there against
    #: thirty-three on the first prompt. The commonest surviving collision is `hi`, 59 sessions —
    #: this system's own opening, sent to every CLI by design, which is the residue
    #: `vendor_binding`'s docstring already names and not something a bigger table can remove.
    "codex": Boilerplate(
        #: NOT `_opens_with`, because one of the six heads is not a tag at all. The tagged five go
        #: through the shared shape; `# AGENTS.md instructions for` is an alternative beside it.
        #: `user_instructions` joined the drop set with the 2026-08-14 provider-lane card, which
        #: names it as codex wrapper material: it is codex's OTHER AGENTS.md injection (the tag
        #: form beside the `# AGENTS.md instructions for` heading form). ZERO occurrences in this
        #: box's 308-message August wire-user sweep — added because the card names it and because
        #: a prompt opening with it is an injection by construction, never the operator's words.
        drop=re.compile(
            r"\s*(?:<(?:" + _OURS + r"|environment_context|turn_aborted|codex_internal_context"
            r"|recommended_plugins|subagent_notification|user_instructions)\b|#\s*AGENTS\.md instructions for\b)"),
        unwrap=re.compile(r"##\s*My request for Codex:\s*(.*)\Z", re.S),
        strip=re.compile(r"<image\b[^>]*>\s*</image>")),
    #: OPENCODE, measured over the live SQLite store 2026-08-15 (1.18.16): 841 user text parts,
    #: and EVERY ONE opens plain — zero `<tag` openers, zero `#` openers. opencode wraps nothing:
    #: no `<user_query>`, no IDE block, no injection riding the user role except the TYPED
    #: `synthetic: true` compaction texts (2 measured), which the typed door owns, not this text
    #: filter. So the entry is the shared `_OURS` drop and nothing else: this system emits those
    #: wrappers into whatever CLI it drives, and a measured-empty vendor list is exactly what the
    #: shared set exists for. Per-store first-prompt collisions: the corpus's own traffic opens
    #: every session with `hi`, same residue as the other lanes; the binder's refusal covers it.
    "opencode": Boilerplate(drop=_opens_with(_OURS)),
    #: HERMES, measured over the live SQLite store 2026-08-15 (v0.16.0): 698 user prompts in cli
    #: sessions, and EVERY ONE opens plain — zero `<tag` openers, zero `#` openers, and the 3
    #: slash-leading rows are file paths, not persisted slash commands. hermes wraps nothing: no
    #: `<user_query>`, no IDE block, no synthetic flag on the user role at all — which is why the
    #: 2026-08-15 pass stopped at the shared `_OURS` drop.
    #:
    #: WHAT THAT PASS MISSED (2026-08-16, the hermes reply-loss card, re-measured over the whole
    #: store — 123 sessions / 12,902 messages): hermes writes MACHINE TEXT INTO THE USER ROLE. It
    #: has no synthetic flag for it (grok has `synthetic_reason`, opencode a typed part; hermes
    #: has nothing but the text head — codex's position exactly), because it injects the text
    #: into the SAME pending-input queue a typed prompt arrives on (`cli.py:12935`/`13073`), so
    #: it becomes an ordinary `user` row that hermes then ANSWERS on screen. All four are hermes'
    #: OWN literals, quoted from its source, and none can be typed by this system:
    #:   `[IMPORTANT: Background process`   46 rows — `tools/process_registry.format_process_
    #:                                      notification`, a background command/watch finishing
    #:                                      while the REPL is idle. 434 assistant rows / 216,244
    #:                                      characters of prose hang off them.
    #:   `[CONTEXT COMPACTION`               6 rows — `agent/context_compressor`'s handoff
    #:                                      summary, re-injected as the first row of the
    #:                                      CONTINUATION session. 294 rows / 93,413 characters.
    #:   `[Your active task list was preserved`  2 rows — `tools/todo_tool`, same boundary.
    #:   `You've reached the maximum number of tool-calling iterations`  4 rows —
    #:                                      `agent/chat_completion_helpers`, the iteration cap.
    #: Left in, every one of them opens a turn the operator never typed, which no ledger turn can
    #: ever match — the reply is withheld for the life of the pane. Dropped, the boundary is
    #: still real (the group opens) but it is a WRAPPER, and `unowned_replies_hermes` counts what
    #: it strands into the operator-visible `reply_unowned:` clause. The openers are anchored, so
    #: an operator who genuinely types one keeps their reply counted rather than dropped.
    "hermes": Boilerplate(drop=re.compile(
        r"\s*(?:<(?:" + _OURS + r")\b"
        r"|\[IMPORTANT: Background process\b"
        r"|\[CONTEXT COMPACTION\b"
        r"|\[Your active task list was preserved\b"
        r"|You've reached the maximum number of tool-calling iterations\b)")),
    #: ANTIGRAVITY, measured over the live corpus 2026-08-15 (agy 1.1.12/1.1.13): 508 USER_INPUT
    #: rows after `vendor_antigravity.user_request_text` strips the
    #: `<USER_REQUEST>`/`<ADDITIONAL_METADATA>` envelope — 507 open plain, and the one `<` opener
    #: is typed prose (`<-- Observatory arrow…`), not a tag. antigravity wraps nothing of its own
    #: beyond the envelope (the typed text is verbatim inside it), so the entry is the shared
    #: `_OURS` drop and nothing else — opencode/hermes' position verbatim.
    "antigravity": Boilerplate(drop=_opens_with(_OURS)),
}

#: The claude drop pattern under its old name, for ``vendor_claude`` — which is claude-only BY
#: CONSTRUCTION, the per-CLI parser shape that made this class of bug visible twice now.
_WRAPPER = BOILERPLATE["claude"].drop


@dataclass(frozen=True)
class Binding:
    status: str
    session: str | None = None
    candidates: tuple = ()
    reason: str = ""
    corroboration: str = NOT_CONSULTED


def usable_prompts(prompts, cli="claude") -> list:
    """The user's own words, with our wrappers removed.

    ``cli`` SELECTS THE BOILERPLATE RULES AND IS NOT COSMETIC — see ``BOILERPLATE``. It defaults to
    claude because every figure in this module was measured there, and an unmeasured name raises
    rather than falling back, because a silent fallback to claude is the bug this whole table
    exists to stop.

    NO FALLBACK TO THE RAW LIST. An earlier version of this filter returned the unfiltered prompts
    when everything was a wrapper, which put the boilerplate straight back and made 14 sessions
    look bindable on text this system had written itself. A session with nothing but wrappers has
    no key, and saying so is the point.
    """
    if cli not in BOILERPLATE:
        raise ValueError(f"no boilerplate measured for {cli!r}; known: {sorted(BOILERPLATE)}")
    rules = BOILERPLATE[cli]
    out = []
    for prompt in prompts:
        if not prompt or not prompt.strip():
            continue
        # STRIP BEFORE UNWRAP BEFORE DROP, and the order is load-bearing at both seams. A codex
        # `<image></image>` marker sits INSIDE the IDE block it is unwrapped out of, so removing
        # fragments first is what leaves the unwrapped request equal to what the ledger recorded.
        if rules.strip:
            prompt = rules.strip.sub(" ", prompt)
            if not prompt.strip():
                continue
        # UNWRAP BEFORE DROP. The inside of a <user_query> can itself be one of our wrappers, and
        # the order that keeps a real prompt is the one that looks inside before deciding.
        if rules.unwrap:
            found = rules.unwrap.search(prompt)
            if found:
                prompt = found.group(1)
        if not prompt.strip() or (rules.drop and rules.drop.match(prompt)):
            continue
        out.append(" ".join(prompt.split()))
    return out


def bind(candidates, sends, *, cli="claude", corroborated=None) -> Binding:
    """Pick the vendor session whose prompts are the ledger's sends.

    ``candidates`` maps a session identifier to its recorded user prompts, in order.
    ``sends`` is what the input ledger recorded us sending to that pane — the one surface on this
    card that has never failed a check, 32 of 32 across the eight corpora, against 100% of the
    run's routing defects landing on the guessed side. That asymmetry is the whole reason the
    ledger is the reference and the vendor file is the thing being identified.

    A candidate matches when its usable prompts are a PREFIX of ours or ours of theirs: a session
    still being written has fewer prompts than the ledger, and a session we joined late has more.
    """
    key = usable_prompts(_names(sends, "sends"), cli)
    keyed = {name: usable_prompts(_names(ps, f"candidates[{name!r}]"), cli)
             for name, ps in candidates.items()}
    if corroborated is not None:
        _names(corroborated, "corroborated")
    keyless = sorted(n for n, ps in keyed.items() if not ps)

    if not key:
        return Binding(UNBINDABLE, candidates=tuple(sorted(keyed)),
                       reason="the ledger sends carry no non-wrapper prompt, so there is no key "
                              "to match on")

    def matches(ps):
        n = min(len(ps), len(key))
        return n > 0 and ps[:n] == key[:n]

    # A CANDIDATE SHORTER THAN THE KEY IS A PREFIX BY CONSTRUCTION, and that is not evidence.
    # A session that sent `hi` and stopped is a prefix of EVERY session that opens with `hi`, so
    # the first version of this function returned BOUND for a week-old stub against our six-prompt
    # run — the exact failure this module's docstring calls the worst available, reached with no
    # boilerplate at all, purely by the length asymmetry. 211 of 459 keyed claude sessions (45%)
    # have exactly one usable prompt, and most are this run's own join messages, so the population
    # grows by one every time the conveyor starts.
    #
    # The docstring's other half is also true: a session STILL BEING WRITTEN legitimately has fewer
    # prompts than the ledger. Prompts cannot tell a live short session from a stale one, so the
    # decision needs one out-of-band fact — and it stays pure by taking it as an argument.
    full = sorted(n for n, ps in keyed.items() if ps and matches(ps) and len(ps) >= len(key))
    short = sorted(n for n, ps in keyed.items() if ps and matches(ps) and len(ps) < len(key))

    if len(full) == 1:
        # A UNIQUE FULL MATCH BINDS ON PROMPTS ALONE and does not consult corroboration. That
        # precedence is what stops a loose caller — "everything modified in the last hour", which
        # in a directory of 30 sessions is a lot — from being dragged onto a stub while the real
        # session is present.
        return Binding(BOUND, session=full[0], candidates=tuple(full))
    if len(full) > 1:
        # THE TIE. The prompts are exhausted here, not merely thin: these sessions are textually
        # identical over the whole key. 22 of 459 keyed claude sessions sit in 10 such groups, and
        # this run's own coder/auditor pair is one of them. Corroboration is the only discriminator
        # left, and using it produces a BOUND rather than a terminal verdict.
        return _narrow(full, corroborated, _TIE_SHAPE.format(n=len(full)))
    if short:
        return _narrow(short, corroborated, _PREFIX_SHAPE.format(n=len(short)))
    return Binding(UNBINDABLE, candidates=tuple(keyless),
                   reason="no candidate's prompts match the ledger"
                          + (f"; {len(keyless)} of them have no usable key at all" if keyless else ""))
