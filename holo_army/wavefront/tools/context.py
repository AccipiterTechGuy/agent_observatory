"""The handle every tool handler receives: where it runs and how it gets authorized."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..gate import Gate


@dataclass
class ToolContext:
    workspace: Path
    gate: Gate
    session: Any = None  # the live Session (for spill paths / state); optional in unit tests
