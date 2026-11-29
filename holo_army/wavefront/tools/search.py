"""grep — ripgrep wrapper with a bounded result count; falls back to system grep when rg is absent."""
from __future__ import annotations

import shutil
import subprocess

from .context import ToolContext
from .registry import ToolSpec

MAX_HITS = 100


def _command(pattern: str, target: str) -> list[str]:
    if shutil.which("rg"):
        # ripgrep honors .gitignore and skips binaries by default.
        return ["rg", "--line-number", "--no-heading", "--color", "never",
                "--max-count", str(MAX_HITS), "-e", pattern, target]
    # Fallback: recursive system grep, skip binaries and the .git dir.
    return ["grep", "-rIn", "--exclude-dir=.git", "-e", pattern, target]


def grep(args: dict, ctx: ToolContext) -> str:
    pattern = args["pattern"]
    rel = args.get("path", ".") or "."
    target = ctx.workspace / rel
    dec = ctx.gate.authorize("read", path=str(target))
    if not dec.allowed:
        return f"error: {dec.reason}"
    if not target.exists():
        return f"error: path not found: {rel}"
    try:
        r = subprocess.run(
            _command(pattern, str(target)),
            cwd=str(ctx.workspace),
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return f"error: grep failed: {e}"
    if r.returncode not in (0, 1):  # 1 == no matches (not an error)
        return f"error: grep error: {(r.stderr or '').strip()}"
    lines = [ln for ln in r.stdout.splitlines() if ln]
    if not lines:
        return f"no matches for {pattern!r}"
    # Make paths workspace-relative and bound the count.
    root = str(ctx.workspace) + "/"
    rel_lines = [ln[len(root):] if ln.startswith(root) else ln for ln in lines]
    truncated = len(rel_lines) > MAX_HITS
    rel_lines = rel_lines[:MAX_HITS]
    body = "\n".join(rel_lines)
    if truncated:
        body += f"\n... ({MAX_HITS}+ matches — narrow the pattern or path)"
    return body


SPECS = [
    ToolSpec(
        name="grep",
        description="Search file contents for a pattern (regex). Returns file:line:match, capped.",
        schema={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "The pattern to search for."},
                "path": {"type": "string", "description": "File or directory to search (default: root)."},
            },
            "required": ["pattern"],
        },
        handler=grep,
        risk_class="read",
    ),
]
