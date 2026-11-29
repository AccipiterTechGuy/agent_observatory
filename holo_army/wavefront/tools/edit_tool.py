"""The `edit_file` tool — wires the SEARCH/REPLACE engine into the registry, gated and contained.

Lives in ``tools`` (not ``edit``) so the ``edit`` engine stays free of any ``tools`` dependency — the
engine is a pure library; this is its tool adapter.

Accepts the edit two ways so it works on both the JSON ceiling and the TEXT floor:
  * structured: ``edit_file(path, search, replace)`` (native tool args), or
  * a raw ``block`` containing one or more ``<<<<<<< SEARCH / ======= / >>>>>>> REPLACE`` blocks.

Reads are contained to the workspace; the write goes through the gate. On a miss the observation is the
"did you mean" recovery (which feeds the reflection loop); ambiguous/no-op edits are refused with the
file left **unchanged**.
"""
from __future__ import annotations

import subprocess

from ..edit.apply import apply_edit
from ..edit.blocks import find_blocks
from ..edit.recover import recovery_message
from ..gate import diff_for_write
from .context import ToolContext
from .registry import ToolSpec


def _repo_files(ctx: ToolContext) -> list[str]:
    try:
        r = subprocess.run(["git", "-C", str(ctx.workspace), "ls-files"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            return [ln for ln in r.stdout.splitlines() if ln]
    except (FileNotFoundError, subprocess.SubprocessError):
        pass
    return [str(p.relative_to(ctx.workspace)) for p in ctx.workspace.rglob("*")
            if p.is_file() and ".git/" not in str(p)]


def _gather(args: dict, ctx: ToolContext):
    path = args.get("path")
    if args.get("search") is not None or args.get("replace") is not None:
        return [(path, args.get("search") or "", args.get("replace") or "")]
    block_text = args.get("block") or args.get("edits") or args.get("content") or ""
    if not block_text.strip():
        return []
    blocks = find_blocks(block_text, valid_files=_repo_files(ctx))
    return [(b.path or path, b.search, b.replace) for b in blocks]


def _apply_one(ctx: ToolContext, path, search: str, replace: str) -> tuple[bool, str]:
    if not path:
        return False, "error: no file path for the edit — include the filename."
    p = ctx.workspace / path
    dec = ctx.gate.authorize("read", path=str(p))
    if not dec.allowed:
        return False, f"error: {dec.reason}"

    if not p.exists():
        if search.strip() == "":
            return _write(ctx, p, path, replace, verb="created")
        return False, (f"error: file not found: {path}. Use write_file to create it, or read_file "
                       f"to check the name.")

    content = p.read_text(encoding="utf-8")
    res = apply_edit(content, search, replace)
    if not res.ok:
        if res.status == "miss":
            return False, recovery_message(path, search, content)
        return False, res.reason  # noop / ambiguous → file unchanged
    return _write(ctx, p, path, res.new_content, before=content, verb="edited", tier=res.tier)


def _emit_diff(ctx: ToolContext, path, before: str, after: str) -> None:
    """Stash the inline unified diff on the session for the TUI to colorize (HA-0.10).

    Model-facing observations stay terse (a diff would bloat the context window); the rich diff
    is a SIDE channel the renderer consumes, never fed back to the model.
    """
    sink = getattr(ctx.session, "render_diffs", None)
    if sink is None:
        return
    diff = diff_for_write(path, before, after)
    if diff:
        sink.append((str(path), diff))


def _write(ctx, p, path, new_content, *, before: str = "", verb: str, tier: str | None = None) -> tuple[bool, str]:
    wdec = ctx.gate.authorize("write", path=str(p))
    if not wdec.allowed:
        return False, f"error: {wdec.reason}"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(new_content, encoding="utf-8")
    _emit_diff(ctx, path, before, new_content)
    suffix = f" (matched via {tier})" if tier else ""
    return True, f"{verb} {path}{suffix}"


def edit_file(args: dict, ctx: ToolContext) -> str:
    blocks = _gather(args, ctx)
    if not blocks:
        return ("error: no SEARCH/REPLACE edit found — pass path+search+replace, or a block with "
                "<<<<<<< SEARCH / ======= / >>>>>>> REPLACE.")
    if len(blocks) == 1:
        _, msg = _apply_one(ctx, *blocks[0])
        return msg
    # multi-block: apply each, report per-file status (each block is independent)
    out = []
    for path, search, replace in blocks:
        ok, msg = _apply_one(ctx, path, search, replace)
        out.append(("ok  " if ok else "FAIL") + f" {path}: {msg}")
    return "\n".join(out)


SPECS = [
    ToolSpec(
        name="edit_file",
        description=(
            "Make a surgical edit to an existing file. Provide `path`, the exact `search` text to "
            "find (copy it verbatim from the file), and the `replace` text to put in its place."
        ),
        schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File to edit, relative to the workspace root."},
                "search": {"type": "string", "description": "Exact existing text to find."},
                "replace": {"type": "string", "description": "Replacement text."},
            },
            "required": ["path", "search", "replace"],
        },
        handler=edit_file,
        risk_class="write",
    ),
]
