"""The outcome of evaluating one pane on one tick — a pure value, no side effects.

``supervisor.tick_once`` returns a list of these; ``runner.py`` is the only thing that ACTS on them
(a ``SEND`` types the word; everything else only records state / logs). Keeping the decision a plain
value is what makes the whole tick pipeline unit-testable without ptyd or FastAPI.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional

from .models import MatchEvidence


class Verdict(str, Enum):
    """What runner.py should do with a pane this tick."""
    SEND = "send"      # type the allowlisted word (the ONLY action that types TEXT into a terminal)
    KEY = "key"        # press ONE allowlisted key (no text) — clears a CLI's own limit panel
    STOP = "stop"      # an always-blocking / safety / exhausted condition — never send, surface it
    WAIT = "wait"      # an actionable match exists but we are inside a backoff / reset window
    WATCH = "watch"    # the CLI is retrying on its own — observe, do not send (native-retry window)
    SKIP = "skip"      # not eligible this tick (busy / ASKING / stale tail) — no state change worth noting
    NOOP = "noop"      # eligible, read, but nothing matched — healthy idle pane


@dataclass(frozen=True)
class Decision:
    """A per-pane verdict plus the context needed to act on / log it."""
    pane_id: str
    verdict: Verdict
    reason: str                       # short machine token, e.g. "asking_gate", "loop_protection"
    rule: Optional[str] = None        # the matched rule name, when a rule drove the decision
    word: Optional[str] = None        # the word to type (SEND only)
    key: Optional[str] = None         # the single key to press (KEY only) — never text
    wait_until: Optional[float] = None  # wall-clock epoch the WAIT clears at (WAIT only)
    matched_text: Optional[str] = None  # the on-screen evidence (for the incident log)
    # WHICH pattern matched and on WHICH line. Without this a false positive cannot be attributed
    # after the fact — the 2026-07-17 19:28 incident row held only the screen's last 200 chars, so
    # nobody could say which keyword had fired.
    evidence: Optional[MatchEvidence] = None
    # Extra audit rows the runner must write alongside this decision: schedule armed / cancelled /
    # deferred. They are events, not verdicts, so they ride along instead of replacing the decision.
    audit: tuple[dict, ...] = ()

    # -- ergonomic constructors (mirror the ARCHITECTURE §3 pseudocode) --------------------------
    @classmethod
    def send(cls, pane_id: str, word: str, rule: str, matched_text: str = "",
             evidence: Optional[MatchEvidence] = None, reason: str = "rule_match",
             audit: tuple[dict, ...] = ()) -> "Decision":
        return cls(pane_id, Verdict.SEND, reason, rule=rule, word=word,
                   matched_text=matched_text or None, evidence=evidence, audit=audit)

    @classmethod
    def press(cls, pane_id: str, key: str, rule: Optional[str] = None, matched_text: str = "",
              evidence: Optional[MatchEvidence] = None, reason: str = "dismiss_panel",
              audit: tuple[dict, ...] = ()) -> "Decision":
        """Press ONE key — the CLI put a panel over its own limit banner and nothing else clears it.

        Deliberately a separate verdict from SEND: a keypress types no text, carries no word, and is
        therefore outside the continue-word allowlist entirely. Keeping it distinct means the
        allowlist boundary in ``sender.send_word`` keeps meaning exactly what it says.
        """
        return cls(pane_id, Verdict.KEY, reason, rule=rule, key=key,
                   matched_text=matched_text or None, evidence=evidence, audit=audit)

    @classmethod
    def stop(cls, pane_id: str, reason: str, rule: Optional[str] = None,
             matched_text: str = "", evidence: Optional[MatchEvidence] = None,
             audit: tuple[dict, ...] = ()) -> "Decision":
        return cls(pane_id, Verdict.STOP, reason, rule=rule, matched_text=matched_text or None,
                   evidence=evidence, audit=audit)

    @classmethod
    def wait(cls, pane_id: str, rule: str, wait_until: Optional[float], reason: str = "schedule",
             evidence: Optional[MatchEvidence] = None, audit: tuple[dict, ...] = ()) -> "Decision":
        return cls(pane_id, Verdict.WAIT, reason, rule=rule, wait_until=wait_until,
                   evidence=evidence, audit=audit)

    @classmethod
    def watch(cls, pane_id: str, reason: str, rule: Optional[str] = None) -> "Decision":
        return cls(pane_id, Verdict.WATCH, reason, rule=rule)

    @classmethod
    def skip(cls, pane_id: str, reason: str, audit: tuple[dict, ...] = ()) -> "Decision":
        return cls(pane_id, Verdict.SKIP, reason, audit=audit)

    @classmethod
    def noop(cls, pane_id: str, reason: str = "no_rule") -> "Decision":
        return cls(pane_id, Verdict.NOOP, reason)

    @property
    def is_send(self) -> bool:
        return self.verdict is Verdict.SEND

    @property
    def is_key(self) -> bool:
        return self.verdict is Verdict.KEY
