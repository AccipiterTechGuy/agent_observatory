"""System prompt + per-turn reminder (HA-0.6).

One template with the slots from BUILD_PLAN HA-0.6:
``[ROLE][ENVIRONMENT(OS, shell, cwd, tools 1-line each)][OUTPUT FORMAT(tool block + SEARCH/REPLACE
grammar)][RULES][EXAMPLE][REMINDER]``. The output-format grammar is restated in a short trailing
reminder **every turn** — small models forget the grammar across a long transcript, so we re-pin it
cheaply (the system reminder trick). Every token here is a token not available for code, so the body
is kept tight.

Provenance: original local-model harness. No "Claude"/"Aider" strings anywhere (07_recommendation.md §5).
"""
from __future__ import annotations

import platform

from ..tools.registry import Registry
from .examples import examples_block

_FLOOR_FORMAT = """\
OUTPUT FORMAT — to act, emit ONE tool call per message:
- If your runtime exposes native tool-calling, use it (one tool, never several at once).
- Otherwise write a fenced block exactly like this — the tool name on its own line, then `arg: value`
  lines (one per argument):

```tool
tool_name
arg_name: value
another_arg: value
```"""

_EDIT_FORMAT = """\
To change an existing file, use `edit_file` with three fields: `path`, `search`, `replace`.
- `search` MUST be copied verbatim from the current file (exact characters and indentation) and match
  exactly one place; if it matches nowhere or in several places the edit is refused — re-read and retry.
- `replace` is the text to put there. Keep edits small and targeted (one change at a time)."""

_RULES = """\
RULES:
- One tool per message; reason over each result before the next call.
- Re-read a file (read_file) before you edit it — never quote code from memory.
- If a tool returns an error, FIX the call; do not repeat the same call verbatim.
- Never repeat a call that already succeeded with the same arguments — you have its result; use it.
- You already know where you are: the workspace root is the working directory in ENVIRONMENT above,
  and `ls` labels the directory it listed. Answer "where am I" from those — never shell out for it.
- When the task is fully done, call `finish` with a one-line summary."""

# The trailing per-turn reminder — restated every send so the grammar never drifts out of context.
# Kept deliberately neutral: it re-pins the one-tool-per-turn rule + how to act, WITHOUT re-stating
# edit-specific wording (an over-emphasis on "verbatim search" right before an argument can nudge a
# weak model into escaping/quoting plain string args like write_file's `content`).
_REMINDER = (
    "Reminder: respond with exactly ONE tool call this turn — a native tool-call, or one ```tool "
    "block. Put each argument's value as plain text (do not wrap it in extra quotes, "
    "and do not wrap write_file content in markdown fences). "
    "Call `finish` when the task is done."
)


def _signature(spec) -> str:
    schema = spec.schema or {}
    props = list(schema.get("properties", {}))
    required = schema.get("required", [])
    parts = [p for p in props if p in required] + [f"[{p}]" for p in props if p not in required]
    return f"{spec.name}({', '.join(parts)})"


def _tool_lines(registry: Registry) -> str:
    # One line per tool: signature + a one-sentence description.
    return "\n".join(f"- {_signature(s)}: {s.description}" for s in registry.specs())


def _environment(workspace: str) -> str:
    try:
        osname = f"{platform.system()} {platform.release()}".strip()
    except Exception:
        osname = "POSIX"
    return f"ENVIRONMENT — OS: {osname or 'POSIX'}; shell: bash; working directory (workspace root): {workspace}"


def turn_reminder() -> str:
    """The short format reminder re-pinned on every model call (HA-0.6)."""
    return _REMINDER


def with_turn_reminder(messages: list[dict]) -> list[dict]:
    """``messages`` with the format reminder re-pinned at the TAIL, for the wire only.

    The reminder must be the last thing the model reads (small models forget the grammar across a
    long transcript), but it must NOT be a trailing ``system`` message: llama-server tolerates one,
    while strict chat templates refuse a system message anywhere but first — Qwen3.5+ under vLLM
    answers HTTP 400 "System message must be at the beginning" (measured 2026-10-27, Qwen3.8-27B,
    when the observatory's local backend moved to vLLM). So it rides on the last user message, or
    — when the tail is a tool result — follows as its own user note. ``messages`` is not mutated.
    """
    note = f"[format reminder]\n{turn_reminder()}"
    if messages and messages[-1].get("role") == "user" and isinstance(messages[-1].get("content"), str):
        last = messages[-1]
        return messages[:-1] + [{**last, "content": f"{last['content']}\n\n{note}"}]
    return messages + [{"role": "user", "content": note}]


def build_system_prompt(
    registry: Registry,
    *,
    workspace: str = ".",
    native: bool = True,
    examples: bool = True,
    extra: str = "",
) -> str:
    """Assemble the full system prompt.

    ``native`` selects the route the few-shot example demonstrates (CEILING vs FLOOR). ``examples``
    toggles the few-shot block — the HA-T-0.6 ablation flips this to prove the example drives the grammar.
    """
    parts = [
        # ROLE
        "You are a focused coding agent working in a local workspace. You complete the user's task by "
        "calling tools, one at a time, and reasoning over their results.",
        # ENVIRONMENT
        _environment(workspace),
        "Available tools:\n" + _tool_lines(registry),
        # OUTPUT FORMAT
        _FLOOR_FORMAT,
        _EDIT_FORMAT,
        # RULES
        _RULES,
    ]
    if examples:
        parts.append(examples_block(native))  # EXAMPLE (few-shot)
    if extra:
        parts.append(extra)
    parts.append(_REMINDER)  # REMINDER (restated again per-turn by the loop)
    return "\n\n".join(parts)
