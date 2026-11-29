"""PatternLoader — read the fenced ``yaml`` rule blocks from the three Markdown rule files,
validate each against the schema, and build a :class:`~loop_engine.models.RuleSet`.

No rule logic is hardcoded here: the engine's behaviour is entirely the rule files
(``loop_engine/rules/{ALWAYS_BLOCKING,CLI_LIMIT_PATTERNS,CLI_ERROR_PATTERNS}.md``). A broken rule is
warned-and-skipped, never fatal, so one bad edit can't take the engine down (CLI_PATTERN_FORMAT.md →
loader behaviour).
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional

import yaml

from .models import (ACTION_ALLOWLIST, GUARD_VISUAL_STATES, Rule, RuleSet,
                     compile_match_patterns)

log = logging.getLogger(__name__)

RULES_DIR = Path(__file__).resolve().parent / "rules"
ALWAYS_BLOCKING_FILE = "ALWAYS_BLOCKING.md"
LIMIT_FILE = "CLI_LIMIT_PATTERNS.md"
ERROR_FILE = "CLI_ERROR_PATTERNS.md"

# The only key a ``guard:`` block may carry now that delay detection is visual_state-based (the old
# last_output_age_seconds / log_file_bytes_unchanged_for_seconds inputs are gone — the engine reads
# the observatory's per-pane visual_state instead). Anything else is rejected.
_ALLOWED_GUARD_KEYS = frozenset({"visual_state_in"})

_FENCE_RE = re.compile(r"```ya?ml\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)


def _extract_yaml_blocks(markdown: str) -> list[str]:
    """Every fenced ```yaml block body, in document order."""
    return [m.group(1) for m in _FENCE_RE.finditer(markdown or "")]


def _coerce_str_list(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, (list, tuple)):
        return tuple(str(v) for v in value)
    return ()


def _build_rule(raw: dict, *, source: str) -> Rule:
    """Validate one parsed YAML mapping → Rule, or raise ValueError with a clear reason."""
    if not isinstance(raw, dict):
        raise ValueError("rule block is not a mapping")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("missing name")
    action = str(raw.get("action") or "").strip()
    if action not in ACTION_ALLOWLIST:
        raise ValueError(f"action {action!r} not in allowlist")

    match = _coerce_str_list(raw.get("match"))

    # KEYWORD-ONLY: the engine acts only on on-screen text. A rule MUST have a `match` list, and a
    # `guard:` (non-keyword trigger, e.g. the old long-idle timer) is rejected outright — this is the
    # hard guarantee that the engine can never again fire without a keyword (two token-burn incidents).
    if raw.get("guard") is not None:
        raise ValueError("guard rules are not supported — the engine is keyword-only (use `match:`)")
    if not match:
        raise ValueError("rule has no `match` list (keyword-only: every rule must match on-screen text)")
    guard_states: frozenset[str] = frozenset()

    match_mode = str(raw.get("match_mode") or "any").strip().lower()
    if match_mode not in ("any", "all"):
        raise ValueError(f"match_mode {match_mode!r} must be 'any' or 'all'")
    regex = bool(raw.get("regex", False))
    try:
        compiled = compile_match_patterns(match, regex)
    except re.error as exc:                          # a bad regex → skip just this rule
        raise ValueError(f"bad regex: {exc}") from exc

    return Rule(
        name=name,
        category=str(raw.get("category") or "").strip(),
        action=action,
        message=str(raw.get("message") or "").strip(),
        severity=(str(raw["severity"]).strip() if raw.get("severity") else None),
        enabled=bool(raw.get("enabled", True)),   # absent ⇒ on; `enabled: false` = operator-disabled
        match=match,
        match_mode=match_mode,
        regex=regex,
        guard_visual_states=guard_states,
        retry_schedule=_coerce_str_list(raw.get("retry_schedule")),
        relative_reset_patterns=_coerce_str_list(raw.get("relative_reset_patterns")),
        reset_time_patterns=_coerce_str_list(raw.get("reset_time_patterns")),
        duration_formats=_coerce_str_list(raw.get("duration_formats")),
        safety_buffer_minutes=int(raw.get("safety_buffer_minutes") or 0),
        send_text=(str(raw["send_text"]) if raw.get("send_text") is not None else None),
        _compiled=compiled,
    )


def _load_file(path: Path) -> tuple[Rule, ...]:
    """Parse one rule file → tuple of valid Rules (bad blocks warned + skipped)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("loop_engine: cannot read rule file %s (%s)", path.name, exc)
        return ()
    rules: list[Rule] = []
    seen: set[str] = set()
    for i, block in enumerate(_extract_yaml_blocks(text)):
        try:
            raw = yaml.safe_load(block)
        except yaml.YAMLError as exc:
            log.warning("loop_engine: bad YAML in %s block #%d — skipped (%s)", path.name, i, exc)
            continue
        if raw is None:
            continue
        # A block is either a single mapping or a YAML list of mappings ("- name: …").
        items = raw if isinstance(raw, list) else [raw]
        for j, item in enumerate(items):
            try:
                rule = _build_rule(item, source=path.name)
            except (ValueError, TypeError) as exc:   # TypeError: e.g. a mapping in safety_buffer_minutes
                log.warning("loop_engine: invalid rule in %s block #%d.%d — skipped (%s)",
                            path.name, i, j, exc)
                continue
            if rule.name in seen:
                log.warning("loop_engine: duplicate rule name %r in %s — skipped", rule.name, path.name)
                continue
            seen.add(rule.name)
            rules.append(rule)
    return tuple(rules)


def load_ruleset(rules_dir: Optional[Path] = None) -> RuleSet:
    """Load all three files into the ordered RuleSet the matcher walks."""
    d = rules_dir or RULES_DIR
    return RuleSet(
        always_blocking=_load_file(d / ALWAYS_BLOCKING_FILE),
        limits=_load_file(d / LIMIT_FILE),
        errors=_load_file(d / ERROR_FILE),
    )
