"""Prompt assembly (HA-0.6): system prompt + few-shot examples + the per-turn format reminder."""
from .examples import examples_block
from .system import build_system_prompt, turn_reminder, with_turn_reminder

__all__ = ["build_system_prompt", "turn_reminder", "with_turn_reminder", "examples_block"]
