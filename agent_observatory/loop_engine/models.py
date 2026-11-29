"""Rule data types — the parsed, validated form of one YAML block from the rule files.

A ``Rule`` knows how to test ITSELF against a pane (text match, or a ``visual_state`` guard); the
ordering/precedence across rules lives in ``matcher.py``. ``RuleSet`` is the three buckets the matcher
walks in order: ALWAYS_BLOCKING ▸ LIMIT ▸ ERROR.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional, Sequence

# The actions a rule may carry (CLI_PATTERN_FORMAT.md → action allowlist). The loader rejects any
# value not in this set, so an edited rule file can never introduce a new capability silently.
ACTION_ALLOWLIST = frozenset({
    "print_hint",
    "continue",
    "retry_with_backoff",
    "wait_until_reset_then_continue",
    "wait_relative_reset_then_continue",
    "wait_relative_or_clock_reset_then_continue",
    "delayed_limit_retry",
    "wait_or_stop_for_manual_model_change",
    "stop",
    "restart",
})

# Actions that actually type the word (everything else only logs / waits / stops).
SENDING_ACTIONS = frozenset({
    "continue",
    "retry_with_backoff",
    "wait_until_reset_then_continue",
    "wait_relative_reset_then_continue",
    "wait_relative_or_clock_reset_then_continue",
    "delayed_limit_retry",
    "wait_or_stop_for_manual_model_change",
})

# The only visual_state values a guard may name. These are the observatory's per-pane (un-promoted)
# states (holo_terminal._set_visual). A guard fires on a DELAY, so only the resting states are valid
# guard targets — never a busy one (working/thinking) or one that needs a human (waiting/ASKING).
GUARD_VISUAL_STATES = frozenset({"idle", "long_idle"})


# Schedule-lifecycle audit event names. They live HERE, in the pure core, because the supervisor
# (pure) names them when it emits an audit event and incidents.py (persistence) only writes them —
# the dependency arrow must keep pointing INTO the core, never out of it (see __init__.py layering).
EVENT_SCHEDULE_ARMED = "schedule_armed"
EVENT_SCHEDULE_CANCELLED = "schedule_cancelled"
EVENT_SCHEDULE_DEFERRED = "schedule_deferred"
EVENT_SCHEDULE_FIRED = "schedule_fired"


# A soft-wrapped sentence is one logical line to the CLI but several physical lines on the captured
# screen. Below this width the "reaches the right margin" signal is too weak to trust.
_MIN_WRAP_WIDTH = 40


def logical_lines(lines: Sequence[str]) -> list[tuple[int, str]]:
    """The screen as ``(first_physical_line_no, text)`` with each soft-wrapped run MERGED into one line.

    A line that reaches the pane's right margin continued on the next one — the terminal wrapped it,
    nobody pressed Enter. The margin is the longest line on screen (width-agnostic: no pane width is
    passed in). Only such runs are joined, so two unrelated lines are never glued together and a
    ``.*`` in a rule still cannot bridge them (the 2026-07-17 ``open_bind_all_interfaces`` failure).
    The merged line REPLACES its physical lines: a rule's negative lookahead must not be able to hit
    the first half on its own.

    Why it exists: Codex prints "You've hit your usage limit. … or try again at 10:44 AM." as ONE
    sentence. On a narrow pane it wraps, line 1 carries the limit but no "try again at", so the
    no-reset-time rule matched it first and armed a blind 3h backoff over a banner that named its
    reset clock.
    """
    stripped = [ln.rstrip() for ln in lines]
    width = max((len(ln) for ln in stripped), default=0)
    out: list[tuple[int, str]] = []
    i = 0
    while i < len(stripped):
        j = i
        while (width >= _MIN_WRAP_WIDTH and j + 1 < len(stripped)
               and len(stripped[j]) >= width - 2 and stripped[j + 1].strip()):
            j += 1
        out.append((i + 1, stripped[i] + "".join(" " + stripped[k].strip() for k in range(i + 1, j + 1))))
        i = j + 1
    return out


@dataclass(frozen=True)
class MatchEvidence:
    """WHICH pattern fired and on WHICH line — the audit answer to "why did this pane get nudged?".

    The 2026-07-17 false positive (pane 6cae4f0f6c43) could not be attributed after the fact because
    the incident row carried only the screen's last 200 chars — not the keyword. Every match now
    carries this, and ``incidents.append`` writes it out (matched_pattern / matched_line).
    """
    rule: str
    pattern: str          # the exact `match:` entry (regex source or substring) that hit
    line: str             # the single screen line it hit on, trimmed
    line_no: int = 0      # 1-based index within the matched window (0 = unknown)

    def to_dict(self) -> dict:
        return {"rule": self.rule, "pattern": self.pattern,
                "line": self.line[:300], "line_no": self.line_no}


@dataclass(frozen=True)
class Rule:
    """One validated rule. Either ``match`` (text) XOR ``guard`` (visual_state), never both."""
    name: str
    category: str
    action: str
    message: str = ""
    severity: Optional[str] = None
    enabled: bool = True                # operator can DISABLE a rule from the Settings editor
    match: tuple[str, ...] = ()
    match_mode: str = "any"             # "any" (OR) | "all" (AND)
    regex: bool = False
    guard_visual_states: frozenset[str] = field(default_factory=frozenset)
    retry_schedule: tuple[str, ...] = ()
    relative_reset_patterns: tuple[str, ...] = ()
    reset_time_patterns: tuple[str, ...] = ()
    duration_formats: tuple[str, ...] = ()
    safety_buffer_minutes: int = 0
    send_text: Optional[str] = None
    # Compiled regexes, populated at construction when ``regex`` is true (cached, pure).
    _compiled: tuple[re.Pattern[str], ...] = field(default=(), repr=False, compare=False)

    @property
    def is_guard(self) -> bool:
        return bool(self.guard_visual_states)

    @property
    def sends(self) -> bool:
        return self.action in SENDING_ACTIONS

    def _pattern_hits_line(self, idx: int, line: str) -> bool:
        """Does match entry ``idx`` hit this ONE line? (case-insensitive; regex or substring)."""
        if self.regex:
            return self._compiled[idx].search(line) is not None if idx < len(self._compiled) else False
        return self.match[idx].lower() in line.lower()

    def find_match(self, text: str) -> Optional[MatchEvidence]:
        """First :class:`MatchEvidence` for this rule against ``text``, or None.

        LINE-SCOPED by design: each pattern is tested against ONE logical line at a time (a
        soft-wrapped sentence counts as one — see :func:`logical_lines`), never the whole window
        joined together. A `.*` in a rule therefore cannot span from the top of the
        screen to the bottom — the exact failure behind the 2026-07-17 `open_bind_all_interfaces`
        false stops, where a repainted screen collapsed into one giant line and `bind.*all` bridged
        unrelated words tens of columns apart.

        ``match_mode: all`` still requires every pattern somewhere in the window (they may legitimately
        sit on different lines of one banner); the reported evidence is the LAST pattern's line, which
        is the one that completed the match.
        """
        if not self.match:
            return None
        lines = logical_lines((text or "").splitlines()) or [(1, "")]
        if self.match_mode == "all":
            last: Optional[MatchEvidence] = None
            for idx in range(len(self.match)):
                hit = next(((n, ln) for n, ln in lines if self._pattern_hits_line(idx, ln)), None)
                if hit is None:
                    return None                       # one pattern missing ⇒ no match at all
                last = MatchEvidence(self.name, self.match[idx], hit[1].strip(), hit[0])
            return last
        for n, line in lines:
            for idx in range(len(self.match)):
                if self._pattern_hits_line(idx, line):
                    return MatchEvidence(self.name, self.match[idx], line.strip(), n)
        return None

    def text_matches(self, text: str) -> bool:
        """True if this rule's ``match`` list hits ``text``. Thin bool wrapper over ``find_match``."""
        return self.find_match(text) is not None

    def guard_matches(self, visual_state: str) -> bool:
        """True if this is a guard rule and the pane's visual_state is one it fires on."""
        return bool(self.guard_visual_states) and (visual_state or "") in self.guard_visual_states


@dataclass(frozen=True)
class RuleSet:
    """The three ordered buckets the matcher walks (first-hit-wins across, in this order)."""
    always_blocking: tuple[Rule, ...] = ()
    limits: tuple[Rule, ...] = ()
    errors: tuple[Rule, ...] = ()

    def __iter__(self):
        yield from self.always_blocking
        yield from self.limits
        yield from self.errors

    @property
    def total(self) -> int:
        return len(self.always_blocking) + len(self.limits) + len(self.errors)

    def by_name(self, name: str) -> Optional[Rule]:
        for r in self:
            if r.name == name:
                return r
        return None


def compile_match_patterns(match: Sequence[str], regex: bool) -> tuple[re.Pattern[str], ...]:
    """Pre-compile a rule's regex match list (no-op for substring rules). Raises on a bad regex so
    the loader can warn-and-skip exactly that rule."""
    if not regex:
        return ()
    # MULTILINE so a rule may anchor to a real line start/end (``^⚠`` / ``$``) — the structural way to
    # say "this is the CLI's error BANNER", not "this word appears somewhere in the agent's prose".
    return tuple(re.compile(m, re.IGNORECASE | re.MULTILINE) for m in match)


# ── Runtime inputs to the pure core (gathered by the I/O shell, passed into tick_once) ────────────

# Per-pane visual_state values that mean the pane is BUSY (actively working) — never nudge these. Note
# both ``working`` and ``thinking``: since the tool-driven status rework, a tool-less / extractor-less
# turn shows ``thinking`` for its whole duration, so treating only ``working`` as busy would nudge a
# pane mid-turn.
BUSY_VISUAL_STATES = frozenset({"working", "thinking"})
# Visual_state values where a human is needed — also never nudge (the pane is waiting on a person).
ATTENTION_VISUAL_STATES = frozenset({"waiting"})
# Visual_state values that are eligible for nudging (resting, not busy, not asking, not dead).
NUDGEABLE_VISUAL_STATES = frozenset({"idle", "long_idle", "finished"})


@dataclass(frozen=True)
class PaneSnapshot:
    """One live pane as the engine sees it this tick (from list_panes_rich + the PaneState getter)."""
    pane_id: str
    dead: bool = False
    visual_state: str = ""
    command: str = ""
    agent_kind: str = ""
    cwd: str = ""            # the pane's working directory — the ownership signal (see enrollment)
    owned_by: str = ""       # another engine owns this pane's driving ("crew"/"train"/"space")

    @property
    def is_busy(self) -> bool:
        return self.visual_state in BUSY_VISUAL_STATES

    @property
    def needs_human(self) -> bool:
        return self.visual_state in ATTENTION_VISUAL_STATES

    @property
    def is_nudgeable(self) -> bool:
        return (not self.dead) and self.visual_state in NUDGEABLE_VISUAL_STATES


@dataclass(frozen=True)
class EngineConfig:
    """The durable loop_engine settings block, normalized (see operator_settings + settings.py)."""
    enabled: bool = False
    auto_enroll: bool = False
    # Does auto_enroll reach run-owned role panes too? Off = the 2026-07-17 ownership guard
    # (only an explicit per-pane ✓ enrols them). See enrollment.is_keep_alive.
    auto_enroll_owned: bool = False
    continue_word: str = "continue"
    allowed_words: tuple[str, ...] = ("continue",)
    enrolled_panes: frozenset[str] = field(default_factory=frozenset)
    excluded_panes: frozenset[str] = field(default_factory=frozenset)
    dry_run: bool = True   # SAFE default: enabling the engine never means "armed" — observe-only first

    @property
    def word_is_allowed(self) -> bool:
        return self.continue_word in self.allowed_words


@dataclass
class PaneRecord:
    """Mutable per-pane engine state. The DURABLE subset is persisted (state_store); the volatile
    change-detection baseline (last_visual_state / last_size / last_mtime) is held in runner RAM and
    is NOT part of this record — it never hits disk (a per-tick write would be pure churn)."""
    pane_id: str
    command: str = ""
    matched_rule: Optional[str] = None
    match_fingerprint: Optional[str] = None
    incident_state: str = "idle"          # "idle" | "native_retry_active"
    native_retry_first_seen_at: Optional[float] = None
    first_detected_at: Optional[float] = None
    last_detected_at: Optional[float] = None
    last_action_at: Optional[float] = None
    retry_count: int = 0
    next_retry_at: Optional[float] = None
    recent_fires: tuple[float, ...] = ()
    total_sends: int = 0          # absolute lifetime send count — NEVER reset (the dumb hard cap)
    last_action: Optional[str] = None

    # ── the DURABLE armed reset-schedule (2026-07-18) ────────────────────────────────────────────
    # When a reset CLOCK/duration is parsed off a limit banner ("resets 10:50pm Europe/Athens") the
    # engine makes a promise: come back at that time and send exactly once. That promise must outlive
    # the evidence — the banner scrolls away, the pane repaints, the recorder tail no longer matches —
    # so it is stored here and cancelled ONLY for a hard reason (see supervisor._cancel_schedule).
    armed_rule: Optional[str] = None
    armed_send_at: Optional[float] = None
    armed_at: Optional[float] = None
    armed_evidence: Optional[str] = None    # the banner line that created the promise (audit)
    armed_defers: int = 0                   # times the fire was deferred (pane busy / at a prompt)

    # Anti-retrigger for the KEY verdict, exactly parallel to match_fingerprint for SEND: the screen
    # a panel-dismissing keypress was already spent on. A panel that does not clear must NOT be hit
    # with Enter every tick — one press per screen, and a genuinely repainted screen re-enables it.
    dismissed_fingerprint: Optional[str] = None

    # An absolute floor no send may cross, set from the rule's retry_schedule on every fire. UNLIKE
    # next_retry_at this survives EVERY reset path — the 2026-07-17 burn happened because a nudge made
    # the pane busy, the busy-recovery reset wiped next_retry_at, and the next tick re-armed a fresh
    # 30s window. The schedule, not the screen fingerprint, is the pacer.
    pace_until: Optional[float] = None
    pace_rule: Optional[str] = None         # which rule's ladder pace_until belongs to

    @property
    def has_armed_schedule(self) -> bool:
        return self.armed_rule is not None and self.armed_send_at is not None

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["recent_fires"] = list(self.recent_fires)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "PaneRecord":
        """Rebuild from persisted JSON with TYPE COERCION — a corrupt/hand-edited state.json (e.g. a
        string ``next_retry_at``) must degrade to a safe default here, not crash a later tick."""
        def _f(v):  # float | None
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        def _s(v):  # str | None
            return str(v) if isinstance(v, str) and v else None
        rec = cls(pane_id=str(d.get("pane_id") or ""))
        rec.command = str(d.get("command") or "")
        rec.matched_rule = _s(d.get("matched_rule"))
        rec.match_fingerprint = _s(d.get("match_fingerprint"))
        rec.incident_state = d.get("incident_state") if d.get("incident_state") in ("idle", "native_retry_active") else "idle"
        rec.native_retry_first_seen_at = _f(d.get("native_retry_first_seen_at"))
        rec.first_detected_at = _f(d.get("first_detected_at"))
        rec.last_detected_at = _f(d.get("last_detected_at"))
        rec.last_action_at = _f(d.get("last_action_at"))
        try:
            rec.retry_count = max(0, int(d.get("retry_count") or 0))
        except (TypeError, ValueError):
            rec.retry_count = 0
        try:
            rec.total_sends = max(0, int(d.get("total_sends") or 0))
        except (TypeError, ValueError):
            rec.total_sends = 0
        rec.next_retry_at = _f(d.get("next_retry_at"))
        rec.armed_rule = _s(d.get("armed_rule"))
        rec.armed_send_at = _f(d.get("armed_send_at"))
        rec.armed_at = _f(d.get("armed_at"))
        rec.armed_evidence = _s(d.get("armed_evidence"))
        try:
            rec.armed_defers = max(0, int(d.get("armed_defers") or 0))
        except (TypeError, ValueError):
            rec.armed_defers = 0
        if rec.armed_send_at is None:          # a half-written promise is no promise
            rec.armed_rule = None
        rec.dismissed_fingerprint = _s(d.get("dismissed_fingerprint"))
        rec.pace_until = _f(d.get("pace_until"))
        rec.pace_rule = _s(d.get("pace_rule"))
        fires = d.get("recent_fires")
        rec.recent_fires = tuple(t for t in (_f(x) for x in fires) if t is not None) if isinstance(fires, (list, tuple)) else ()
        rec.last_action = _s(d.get("last_action"))
        return rec
