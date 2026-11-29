"""Bounded reflection: turn a failed tool result into a corrective nudge, but cap the retries.

A weak local model can loop forever re-emitting the same broken call. We allow at most
``max_reflections`` (default 3, mirroring aider's bound in ``base_coder.py``) consecutive failed
tool results before stopping with a clear message; any success resets the counter.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Reflector:
    max_reflections: int = 3
    count: int = 0

    def note_failure(self) -> bool:
        """Record a failed tool result. Returns True if reflection may continue, False if exhausted."""
        self.count += 1
        return self.count <= self.max_reflections

    def note_success(self) -> None:
        self.count = 0


def repeat_observation(action_name: str, raw_observation: str) -> str:
    """Append a nudge to a SUCCESSFUL result the model has already produced verbatim.

    A weak model can spin on a tool that keeps succeeding (nine identical `ls .` calls, every one ✓):
    the failure-based reflection bound never trips because nothing failed. Same tool + same arguments
    + same observation is, by definition, no new information — so we say so out loud.
    """
    return (
        f"{raw_observation}\n\n"
        f"You already ran exactly this `{action_name}` call and saw this result — repeating it gives "
        f"you no new information. Do something different: use what you already know, call a different "
        f"tool or different arguments, or call `finish`."
    )


def corrective_observation(action_name: str, raw_observation: str) -> str:
    """Append a short, teaching nudge to a failed tool result so the next turn fixes the call."""
    return (
        f"{raw_observation}\n\n"
        f"The `{action_name}` call did not succeed. Read the message above, then try a corrected "
        f"approach — do not repeat the same call verbatim."
    )
