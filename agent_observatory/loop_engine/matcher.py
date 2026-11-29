"""RuleMatcher — apply a RuleSet to a pane, first-hit-wins in the fixed precedence order.

Precedence (CLI_PATTERN_FORMAT.md → "Matcher precedence"): ALWAYS_BLOCKING ▸ LIMIT ▸ ERROR. Within a
file, document order. LIMIT before ERROR so a real quota cap is treated as a wait-for-reset, never a
fast transient retry. Text rules and ``visual_state`` guard rules are matched separately — the
supervisor tries text first, then the delay guard — so this module exposes both.

Every text match carries :class:`~loop_engine.models.MatchEvidence` — WHICH pattern hit and on WHICH
line. That is what makes an incident row attributable after the fact (2026-07-17: a false-positive
send could not be explained because the row held only the screen's last 200 chars, not the keyword).

A rule with ``enabled: false`` (operator switched it off in the Settings rules editor) is skipped
here, so disabling is a single choke point rather than a filter every caller must remember.
"""
from __future__ import annotations

from typing import Optional, Sequence

from .models import MatchEvidence, Rule, RuleSet


# ── text rules ────────────────────────────────────────────────────────────────────────────────────
def first_text_match_ev(rules: Sequence[Rule],
                        text: str) -> Optional[tuple[Rule, MatchEvidence]]:
    """First enabled TEXT rule (in order) whose ``match`` hits ``text``, paired with its evidence."""
    for rule in rules:
        if not rule.enabled or not rule.match:
            continue
        ev = rule.find_match(text)
        if ev is not None:
            return rule, ev
    return None


def first_text_match(rules: Sequence[Rule], text: str) -> Optional[Rule]:
    """First enabled TEXT rule (in order) whose ``match`` hits ``text``. Guard rules are skipped."""
    hit = first_text_match_ev(rules, text)
    return hit[0] if hit is not None else None


def match_text_ev(ruleset: RuleSet, text: str) -> Optional[tuple[Rule, MatchEvidence]]:
    """Walk the three buckets in precedence order for a TEXT hit, with evidence."""
    return (first_text_match_ev(ruleset.always_blocking, text)
            or first_text_match_ev(ruleset.limits, text)
            or first_text_match_ev(ruleset.errors, text))


def match_text(ruleset: RuleSet, text: str) -> Optional[Rule]:
    """Walk the three buckets in precedence order for a TEXT hit (ALWAYS_BLOCKING ▸ LIMIT ▸ ERROR)."""
    hit = match_text_ev(ruleset, text)
    return hit[0] if hit is not None else None


# ── visual_state guard rules (the loader rejects these; kept for direct construction) ─────────────
def first_guard_match(rules: Sequence[Rule], visual_state: str) -> Optional[Rule]:
    """First enabled GUARD rule (in order) whose ``visual_state_in`` contains ``visual_state``."""
    for rule in rules:
        if rule.enabled and rule.is_guard and rule.guard_matches(visual_state):
            return rule
    return None


def match_guard(ruleset: RuleSet, visual_state: str) -> Optional[Rule]:
    """Walk the three buckets for a visual_state DELAY guard hit (same precedence order)."""
    return (first_guard_match(ruleset.always_blocking, visual_state)
            or first_guard_match(ruleset.limits, visual_state)
            or first_guard_match(ruleset.errors, visual_state))
