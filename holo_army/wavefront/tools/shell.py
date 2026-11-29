"""bash — one captured command, **gated** (risk_class=exec). Output capped.

Background bash and spill-to-file are HA-1.8; this is the synchronous, captured, gated core.
"""
from __future__ import annotations

import re
import subprocess

from .context import ToolContext
from .registry import ToolSpec

TIMEOUT_S = 30
MAX_OUTPUT = 8000  # chars; spill-to-file is HA-1.8

# --- THIN command denylist (SANDBOX_PLAN §HA-S-C) — THEATER-WITH-A-PURPOSE, *NOT* the wall. -----
# This is deliberately a tiny, legible regex over a handful of never-legit patterns. It is NOT the
# security mechanism and CANNOT be: a jailed `python -c …` (or `eval`, or a renamed binary) bypasses
# it trivially. The REAL walls are the bwrap fs jail (no /home, no repo — HA-S-A) and the netns
# (only :8090 reachable — HA-S-F), under a cgroup cap (HA-S-C). The denylist exists ONLY so an
# obviously-wrong command earns a fast, legible TEACHING refusal at the harness layer (a returned
# string, never an exception — the loop keeps going and the model learns) instead of silently being
# stopped by the jail with a confusing errno. Keep it SHORT; do not grow it into a fake sandbox.
_DENY = re.compile(
    r"restart_observatory"          # the exact incident script (HA-S-A R1)
    r"|:803[12]\b"                  # V1 observatory ports (:8031 app, :8032) — off-limits
    r"|:813[12]\b"                  # V2 observatory ports (:8131 app, :8132) — off-limits
    r"|\brm\s+-rf\s+/(?:\s|$)"      # rm -rf / (root wipe), not rm -rf /workspace/foo
    r"|\bshutdown\b"               # host power control
    r"|\breboot\b",
)


def denylist_refusal(cmd: str):
    """Return a TEACHING refusal string iff `cmd` matches the thin denylist, else None. Pure +
    importable so HA-T-S-C can assert the patterns directly. See module docstring: legibility, not
    security — the jail+netns are the walls."""
    if _DENY.search(cmd):
        return (
            "error: refused by the thin command denylist (defense-in-depth, not the wall). "
            "That pattern is never legitimate for a jailed soldier — the observatory restart "
            "script / its ports (:8031,:8032 and V2 :8131,:8132) / host power / root wipe are "
            "all off-limits. "
            "Do your work inside /workspace and talk to the model on :8090 only."
        )
    return None


def bash(args: dict, ctx: ToolContext) -> str:
    cmd = args.get("cmd") or args.get("command") or ""
    if not cmd.strip():
        return "error: empty command."
    refusal = denylist_refusal(cmd)
    if refusal is not None:
        return refusal
    dec = ctx.gate.authorize("exec", detail=cmd)
    if not dec.allowed:
        return f"error: {dec.reason}"
    try:
        r = subprocess.run(
            ["bash", "-c", cmd],
            cwd=str(ctx.workspace),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return f"error: command timed out after {TIMEOUT_S}s: {cmd}"
    out = (r.stdout or "") + (r.stderr or "")
    if len(out) > MAX_OUTPUT:
        out = out[:MAX_OUTPUT] + f"\n... (output truncated at {MAX_OUTPUT} chars)"
    return f"$ {cmd}\n(exit {r.returncode})\n{out}".rstrip()


SPECS = [
    ToolSpec(
        name="bash",
        description="Run a single shell command in the workspace and capture stdout+stderr+exit code. "
        "This is gated: it does not run until approved.",
        schema={
            "type": "object",
            "properties": {"cmd": {"type": "string", "description": "The shell command to run."}},
            "required": ["cmd"],
        },
        handler=bash,
        risk_class="exec",
    ),
]
