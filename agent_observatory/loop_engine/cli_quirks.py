"""Per-CLI terminal quirks — behaviour that belongs to ONE CLI's screen, never to the engine.

A terminal is CLI-specific. Every entry here names the CLI it belongs to and the screen shape that
justifies it, so a quirk can never silently widen into a rule about all panes. Nothing in this module
decides whether to SEND — it only says whether a CLI's screen may still be *read* for a limit banner.

ANTIGRAVITY (``agy``) — the survey-over-banner quirk (live incident, run 2026-07-29_0001)
    ``agy`` paints an unsolicited rating survey directly underneath its own quota banner::

        ⚠ Individual quota reached. Please upgrade your subscription ... Resets in 1h34m2s.
        Error ID: 95461d4a-c3d1-4fe8-a2be-d60723785776-7

         How's the CLI experience so far? Help us improve:
         [1] Good  [2] Fine  [3] Bad  [0] Skip

    The survey is a real prompt, so ``safety.looks_interactive`` correctly refuses to type into it.
    But that gate sits ABOVE trigger matching in ``supervisor.evaluate_pane``, so the banner behind
    the survey was never even looked at: the pane was skipped ``prompt_gate`` every tick for over an
    hour and no reset schedule was ever armed. The auditor pane of train run 2026-07-29_0001 sat at a
    quota that had already cleared, while the conveyor engine waited on it.

    OBSERVING IS NOT TYPING. For ``agy`` the supervisor may read past the prompt gate far enough to
    ARM a reset schedule; the send itself still goes through ``_fire_armed``, which re-runs both
    prompt checks at send time and DEFERS (never drops) while the survey is up. So the promise is
    made now and kept later, and the no-send invariant is untouched.

    Scoped to ``agy`` deliberately: no other wired CLI is known to stack a menu on its limit banner,
    and a CLI that does must be added here with its own screen evidence.

CLAUDE CODE (``claude``) — the limit PANEL quirk (live pane f8d1900c1937, 2026-07-31)
    Claude Code no longer just prints its session-limit banner and idles. It parks a blocking choice
    panel on top of it and waits for a keystroke::

        ⎿  You've hit your session limit · resets 5:50pm (Europe/Athens)
        ▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
         What do you want to do?

         ❯ 1. Stop and wait for limit to reset
           2. Upgrade your plan

         Enter to confirm · Esc to cancel

    That panel broke the engine three ways at once:
      1. ``❯ 1.`` is a numbered menu, so holo_terminal's ASKING heuristic flips the pane to
         ``waiting`` — the runner's change gate then refuses to even READ the pane, and GATE 0 skips
         it as "asking". The banner behind the panel, which carries the reset clock, is never seen.
      2. Even once read, ``arms_through_prompt`` was Antigravity-only, so no schedule was armed.
      3. The panel does not clear on its own. It waits for a human forever, so an armed send would
         have deferred every 60s until the defer window expired.

    So the pane sat at a limit that had ALREADY reset, with no schedule armed and no keep-going ever
    sent — the exact failure this quirk exists to end.

    THE DISMISSAL IS STRUCTURE-GATED, NOT A GENERIC "PRESS ENTER AT PROMPTS". ``dismiss_key`` returns
    ``enter`` only when the panel's own shape is on screen AND the ``❯`` cursor is sitting on the
    "Stop and wait for limit to reset" option — i.e. Enter can only ever confirm the harmless choice.
    Arrow the cursor to "Upgrade your plan" and the engine keeps its hands off.

    A PAST CLOCK ON THIS PANEL MEANS ALREADY-CLEARED. The panel is *blocking*, so it is proof the
    banner is current rather than scrolled history. "resets 5:50pm" read at 6:34pm therefore means the
    window has cleared, not that it clears at 5:50pm tomorrow — see ``supervisor._initial_wait``'s
    ``roll_past`` argument, which this quirk turns off.

KIMI (``kimi``) — the cache-expired PANEL quirk (live pane 8e5884960547, 2026-08-10)
    After a long idle, Kimi refuses to send the next message until the operator picks how to pay for
    the re-sent history::

        This session has been idle for 3h and is ~320k tokens.
        ↑↓ navigate · Enter select · Esc cancel

        Cache expired — the next message re-sends the entire history at full price.
          › Compact and continue   one-time compact cost · cheapest way to keep this topic
            Start a new session     zero context cost · best for a new task
            Continue as-is          full history kept · highest cost per turn
            Don't ask me again

    Same shape as Claude's panel with one worse twist: Kimi's footer is "Enter select · Esc cancel"
    and its cursor is a bare ``›`` on a WORDED option, so neither holo_terminal's ASKING heuristic
    (``❯ 1.`` numbered lists) nor ``safety.looks_interactive`` (bracket menus / y/N) saw a prompt at
    all. The pane read as plain idle, which is worse than the Claude stall: the engine would have
    typed its continue WORD into an arrow-key menu. ``safety`` now knows this footer, so the panel
    routes through the prompt gate like every other menu, and this quirk answers it.

    THE ANSWER IS "Compact and continue", AND ONLY WHILE IT IS THE SELECTED OPTION. ``dismiss_key``
    returns ``enter`` only when the cache-expired line AND the cursor on "Compact and continue" are
    both on screen — the one option that keeps the topic at a one-time cost. "Continue as-is" (full
    price every turn) and "Don't ask me again" (a durable setting change) are never confirmed by the
    engine; move the cursor and it keeps its hands off.

    NO CLOCK, SO NO PROMISE — BUT THE PANEL STILL GETS ANSWERED. Unlike a limit banner this screen
    carries no reset time, so ``supervisor._prompt_gate`` learned to press the key on a panel that has
    no armed schedule behind it. The keep-going word that follows rides the ordinary ERROR ladder
    (``kimi_cache_expired_panel``), typed only once the panel is gone and the pane is idle again.
"""
from __future__ import annotations

import re
from typing import Optional, Sequence

from common import popups

from .models import PaneSnapshot

# THE WORDING of both panels lives in the pop-up catalogue (common.popups — one home for every
# pop-up's words, 2026-11-12). The line-anchored STRUCTURE below stays here, with its tests.
_LIMIT_PANEL = popups.entry("claude-limit-panel")
_KIMI_PANEL = popups.entry("kimi-cache-expired-panel")
_LIMIT_SAFE = "|".join(re.escape(o) for o in _LIMIT_PANEL.options
                       if o.lower().startswith("stop and wait"))

# The pane commands that mean "this is Antigravity". `agy` is the binary the observatory spawns
# (AGENT_ARGV / CREW_RUNTIME entries); the long form is accepted so a relabelled pane still matches.
_ANTIGRAVITY_COMMANDS = frozenset({"agy", "antigravity"})
# The pane command that means "this is Claude Code".
_CLAUDE_COMMANDS = frozenset({"claude"})
# The pane commands that mean "this is Kimi" (holo_terminal labels both binaries `kimi`).
_KIMI_COMMANDS = frozenset({"kimi", "kimi-cli"})

# The panel's question line. Anchored per-line (the capture may carry a box gutter).
_PANEL_QUESTION_RE = re.compile(r"^[\s│|]*" + re.escape(_LIMIT_PANEL.match[0]) + r"\s*$",
                                re.MULTILINE)
# The selector cursor PARKED ON the wait-for-reset option. Both halves matter: `❯` (or `>`) means
# "Enter confirms THIS line", and the wording means that line is the harmless one.
_PANEL_SAFE_CHOICE_RE = re.compile(
    r"^[\s│|]*[❯>]\s*\d+\.\s*(?:" + _LIMIT_SAFE + r")\b",
    re.MULTILINE | re.IGNORECASE,
)


# Kimi's cache-expired panel. The question line names the cost decision; the cursor line says which
# option Enter would take. `›` is Kimi's selector; `❯`/`>` are accepted so a re-themed build still
# matches. The option wording is required — a bare cursor could be sitting on "Continue as-is".
# ONE decoration glyph is allowed after the gutter so a bullet/warning icon in front of either line
# does not break the anchor. The list is deliberately not "any punctuation": `#` and `//` must stay
# unmatched, or this repo's own docs about the panel would trigger the rule while an agent edits them.
# The line anchor is what keeps an agent's PROSE ("the cache expired, so I'll compact and continue")
# from matching at all.
_KIMI_CACHE_QUESTION_RE = re.compile(
    r"^[\s│|]*(?:[⚠✗✖×!●•◍◆▲]\s*)?" + re.escape(_KIMI_PANEL.match[0]) + r"\b",
    re.MULTILINE | re.IGNORECASE)
_KIMI_COMPACT_CHOICE_RE = re.compile(
    r"^[\s│|]*[›❯>▸▶➤]\s*" + re.escape(_KIMI_PANEL.answer) + r"\b", re.MULTILINE | re.IGNORECASE)


# Probe screens for :func:`describe` — the shapes the screen-scoped quirks key on, so the operator
# table is answered by the real predicates instead of a hand-maintained second list.
_PROBE_PANEL = "   What do you want to do?\n\n   ❯ 1. Stop and wait for limit to reset\n"
_PROBE_SURVEY = " How's the CLI experience so far?\n [1] Good  [2] Fine  [3] Bad  [0] Skip\n"
_PROBE_KIMI_PANEL = ("  Cache expired — the next message re-sends the entire history at full price.\n"
                     "    › Compact and continue   one-time compact cost\n")


def is_antigravity(pane: PaneSnapshot) -> bool:
    """True if this pane is running the Antigravity CLI (``agy``)."""
    return (pane.command or "").strip().lower() in _ANTIGRAVITY_COMMANDS


def is_claude(pane: PaneSnapshot) -> bool:
    """True if this pane is running Claude Code (``claude``)."""
    return (pane.command or "").strip().lower() in _CLAUDE_COMMANDS


def claude_limit_panel(screen: str) -> bool:
    """True if ``screen`` shows Claude's limit panel with the cursor on the wait-for-reset option.

    Both halves are required — the question line alone is not enough to know WHAT Enter would
    confirm, and the option line alone could be any menu quoting similar words.
    """
    if not screen:
        return False
    return bool(_PANEL_QUESTION_RE.search(screen)) and bool(_PANEL_SAFE_CHOICE_RE.search(screen))


def is_kimi(pane: PaneSnapshot) -> bool:
    """True if this pane is running Kimi (``kimi`` / ``kimi-cli``)."""
    return (pane.command or "").strip().lower() in _KIMI_COMMANDS


def kimi_cache_panel(screen: str) -> bool:
    """True if ``screen`` shows Kimi's cache-expired panel with the cursor on "Compact and continue".

    Both halves are required, for the same reason as Claude's panel: the question line alone does not
    say what Enter would buy, and a cursor alone could be parked on "Continue as-is" (full price every
    turn) or "Don't ask me again" (a durable setting the engine has no business changing).
    """
    if not screen:
        return False
    return bool(_KIMI_CACHE_QUESTION_RE.search(screen)) and bool(_KIMI_COMPACT_CHOICE_RE.search(screen))


def panel_on_screen(pane: PaneSnapshot, screen: str) -> bool:
    """This CLI's own blocking panel is up — WHATEVER the cursor is sitting on.

    Deliberately weaker than :func:`blocking_panel`: it answers "is a menu owning this screen?", not
    "may Enter be pressed?". The supervisor routes such a screen through the prompt gate so the
    continue WORD is never typed into a menu, even when the cursor has been moved off the one option
    the engine would confirm — the case where ``dismiss_key`` (rightly) goes quiet.
    """
    if not screen:
        return False
    if is_claude(pane):
        return bool(_PANEL_QUESTION_RE.search(screen))
    if is_kimi(pane):
        return bool(_KIMI_CACHE_QUESTION_RE.search(screen))
    return False


def blocking_panel(pane: PaneSnapshot, screen: str) -> bool:
    """True if this CLI's own *blocking* panel is on screen right now.

    A blocking panel is proof that what is behind it is CURRENT rather than scrolled history — which
    is what lets a past reset clock read as "already cleared" instead of "same time tomorrow"
    (``supervisor._initial_wait``'s ``roll_past``).
    """
    return (is_claude(pane) and claude_limit_panel(screen)) or (is_kimi(pane) and kimi_cache_panel(screen))


def may_arm_through_prompt(pane: PaneSnapshot) -> bool:
    """CLI-level (screen-free) form of :func:`arms_through_prompt`.

    The runner's cheap change gate uses this to decide whether a pane at a prompt is worth READING at
    all — it has no screen yet, so it can only ask "is this one of the CLIs that stacks a prompt on
    its own limit banner?". Reading is not typing; the send path is unchanged.
    """
    return is_antigravity(pane) or is_claude(pane) or is_kimi(pane)


def arms_through_prompt(pane: PaneSnapshot, screen: str = "") -> bool:
    """May this CLI's screen still be read for a limit banner while a prompt is on it?

    True for Antigravity on any screen (see the survey-over-banner quirk above), and for Claude Code /
    Kimi only when the screen is that CLI's own blocking panel. A True here buys the right to ARM a
    durable reset schedule (and to answer the panel), never the right to send: the send path re-checks
    every prompt gate.
    """
    if is_antigravity(pane):
        return True
    return blocking_panel(pane, screen)


def describe(commands: Sequence[str]) -> list[dict]:
    """How the engine delivers to each of ``commands`` — the operator-facing quirk table.

    DERIVED, NEVER RESTATED. Every row is produced by calling the SAME predicates the tick calls, on
    a probe pane carrying that command and (for the screen-scoped quirks) the real panel/survey shape
    they key on. A quirk added above therefore shows up in Settings with no second edit, and the
    table can never claim a behaviour the engine does not actually have — which is the only way a
    "here is what the engine does to your pane" readout is worth showing at all.

    Row shape: ``{cli, sends, arms_through_prompt, dismiss_key, note}``. ``sends`` is True for every
    CLI: typing the allowlisted continue word is the engine's one universal action.
    """
    rows: list[dict] = []
    for cmd in commands:
        pane = PaneSnapshot(pane_id="", command=cmd)
        arms_any = arms_through_prompt(pane, _PROBE_SURVEY)
        arms_panel = (arms_through_prompt(pane, _PROBE_PANEL)
                      or arms_through_prompt(pane, _PROBE_KIMI_PANEL))
        key = dismiss_key(pane, _PROBE_PANEL) or dismiss_key(pane, _PROBE_KIMI_PANEL)
        if key and is_kimi(pane):
            note = ("Answers Kimi's cache-expired panel with one Enter (only while › is on "
                    "\"Compact and continue\"), then sends the word once it has compacted.")
        elif key:
            note = ("Clears Claude's session-limit panel with one Enter (only while ❯ is on "
                    "\"Stop and wait for limit to reset\"), then sends the word at the reset time.")
        elif arms_any:
            note = ("Reads its limit banner even behind its own rating survey, so the reset clock is "
                    "still armed. Never typed into while the survey is up.")
        elif arms_panel:
            note = "Reads its limit banner behind its own prompt to arm the reset clock."
        else:
            note = "Types the continue word when a rule matches. Never typed into at a prompt."
        rows.append({"cli": cmd, "sends": True, "arms_through_prompt": bool(arms_any or arms_panel),
                     "dismiss_key": key, "note": note})
    return rows


def dismiss_key(pane: PaneSnapshot, screen: str) -> Optional[str]:
    """The ONE key that answers this CLI's own blocking panel, or None to keep hands off.

    Two CLIs park such a panel, and each has exactly ONE option the engine may confirm: Claude's
    "Stop and wait for limit to reset" and Kimi's "Compact and continue". The key is returned only
    while the cursor is already sitting on that option, so the Enter can confirm nothing else. Every
    other CLI, every other screen, and any screen where the cursor has been moved returns None.
    """
    if blocking_panel(pane, screen):
        return "enter"
    return None
