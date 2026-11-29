"""finish — clean loop exit. The controller treats this tool specially (stops the turn)."""
from __future__ import annotations

from .context import ToolContext
from .registry import ToolSpec


def finish(args: dict, ctx: ToolContext) -> str:
    return (args.get("message") or args.get("summary") or "done").strip()


SPECS = [
    ToolSpec(
        name="finish",
        description="Call this when the task is complete. Pass a one-line summary of what you did.",
        schema={
            "type": "object",
            "properties": {"message": {"type": "string", "description": "One-line summary of the result."}},
        },
        handler=finish,
        risk_class="read",
    ),
]
