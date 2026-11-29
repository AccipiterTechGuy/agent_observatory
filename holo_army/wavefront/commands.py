"""Operator-defined custom commands (item 12) — the soldier's named-shortcut seam.

Delivery is the fixed-key env var ``WAVEFRONT_CUSTOM_COMMANDS`` carrying a JSON array of
``{"name": ..., "command": ...}`` objects. The observatory Settings page (loopback operator surface)
edits the list; ``actions.spawn_wavefront_pane`` sets the var LITERALLY in the spawn env, which keeps
``WAVEFRONT_ARGV`` a frozen allowlist and rides the same env path every other ``WAVEFRONT_*`` setting
uses. Empty/absent var == today's behavior exactly.

The soldier reads the list at boot (env-driven, like the rest of ``config``), surfaces the names in
``/help``, and runs a command when the operator types ``/<name>`` at the REPL. A custom command runs
verbatim in the pane's workspace with the soldier's own privileges — it is pre-approved by definition
(the operator both configured it in Settings and typed it here), so it reuses the ``bash`` tool's thin
denylist + timeout + output cap but with an auto-approving gate. Parsing is PURE + non-raising so the
unit test can target this seam directly and a malformed payload never kills the soldier on launch.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

# A slash-command-safe NAME token (must mirror operator_settings.store._WAVEFRONT_CMD_NAME_RE): no
# spaces/metacharacters, since the operator invokes it as ``/<name>``.
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_MAX = 50            # cap the count (mirrors the store)
_LINE_MAX = 2000     # cap the command length (mirrors the store)


@dataclass(frozen=True)
class CustomCommand:
    name: str
    command: str


def parse(raw: str | None) -> list[CustomCommand]:
    """Parse the JSON env payload into a validated, de-duped list. NON-raising: any bad shape /
    empty name or line / bad token / duplicate is dropped, and a completely unparseable payload
    yields ``[]`` (== today's behavior)."""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(data, list):
        return []
    out: list[CustomCommand] = []
    seen: set[str] = set()
    for item in data[:_MAX]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip()
        command = str(item.get("command", "")).strip()
        if not name or not command or not _NAME_RE.fullmatch(name) \
                or len(command) > _LINE_MAX or name in seen:
            continue
        seen.add(name)
        out.append(CustomCommand(name=name, command=command))
    return out


def from_env(env: dict | None = None) -> list[CustomCommand]:
    """The custom commands this soldier was spawned with (reads ``WAVEFRONT_CUSTOM_COMMANDS``)."""
    source = env if env is not None else os.environ
    return parse(source.get("WAVEFRONT_CUSTOM_COMMANDS"))


def find(commands: list[CustomCommand], name: str) -> CustomCommand | None:
    """Look up a command by its exact name (the operator typed ``/<name>``)."""
    for c in commands:
        if c.name == name:
            return c
    return None


def run(command: CustomCommand, workspace) -> str:
    """Run an operator custom command verbatim in ``workspace``, reusing the ``bash`` tool's thin
    denylist + timeout + output cap. Operator-invoked => pre-approved, so an auto-approving gate is
    used (the operator configured it in Settings and typed the shortcut). Returns the captured
    ``$ cmd / (exit N) / output`` string, exactly like the tool."""
    from pathlib import Path

    from .gate import Gate
    from .tools.context import ToolContext
    from .tools.shell import bash

    ws = Path(workspace)
    ctx = ToolContext(workspace=ws, gate=Gate(ws, auto_approve_exec=True))
    return bash({"cmd": command.command}, ctx)
