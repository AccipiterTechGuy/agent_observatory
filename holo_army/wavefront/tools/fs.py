"""File tools: read_file (line-numbered, windowed), write_file (whole-file), ls (.gitignore-aware)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from .context import ToolContext
from .registry import ToolSpec

MAX_READ_LINES = 400  # window cap so a huge file never blows the context window


def _unwrap_double_encoded(content: str) -> str:
    """Recover content a weak model double-encoded as a JSON string literal.

    Some local models, after already returning the tool-call `arguments` as JSON, additionally wrap a
    plain string argument in its own JSON quotes — so `content` arrives as the literal 4 chars `"hi"`
    instead of `hi` (same llama.cpp-class over-escaping family as the `arguments` object-OR-string
    quirk normalized in model/client.py). We undo exactly ONE such layer, and only when it is
    unambiguous: the value must start and end with a double-quote, parse as a JSON *string*, AND carry
    a JSON backslash-escape (e.g. \\n / \\t / \\") — the fingerprint of an encoded payload. A short
    legitimately-quoted file like "hi" has no escapes, so it is left untouched. Conservative by design
    — never guesses.
    """
    s = content
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"' and "\\" in s:
        try:
            decoded = json.loads(s)
        except json.JSONDecodeError:
            return content
        if isinstance(decoded, str):
            return decoded
    return content


def _recover_escaped_newlines(content: str) -> str:
    """Repair content a weak model emitted with JSON-style whitespace escapes (\\n, \\t) but WITHOUT
    the surrounding quotes `_unwrap_double_encoded` looks for — so a whole file collapses onto ONE
    physical line (often hidden behind a leading '#', so it even py_compiles to a no-op). The
    fingerprint is unambiguous: ZERO real newlines yet several literal '\\n' escapes — no genuine
    multi-line source file has zero newlines, and a legitimate one-liner (`print("\\n")`) has too few
    escapes to trip the threshold. Conservative by design: left untouched unless BOTH hold."""
    if "\n" in content or content.count("\\n") < 2:
        return content
    s = content
    # A model JSON-string-encoding the payload sometimes emits only ONE wrapping quote (asymmetric)
    # — strip a lone leading/trailing bare '"' so it doesn't survive as a syntax error. Only in this
    # already-collapsed branch, and never an escaped \" (a legit trailing string char).
    if s.endswith('"') and not s.endswith('\\"'):
        s = s[:-1]
    if s.startswith('"'):
        s = s[1:]
    return (s.replace("\\r\\n", "\n").replace("\\n", "\n")
             .replace("\\t", "\t").replace("\\r", "\n"))


def _resolve(ctx: ToolContext, rel: str) -> Path:
    return (ctx.workspace / rel)


def _display_rel(workspace: Path, target: Path) -> str:
    """The listed directory as the model should see it: workspace-relative, '.' at the root."""
    try:
        r = target.resolve().relative_to(workspace.resolve())
    except (ValueError, OSError):
        return str(target)
    return str(r) if str(r) != "." else "."


def read_file(args: dict, ctx: ToolContext) -> str:
    rel = args["path"]
    p = _resolve(ctx, rel)
    dec = ctx.gate.authorize("read", path=str(p))
    if not dec.allowed:
        return f"error: {dec.reason}"
    if not p.exists():
        return f"error: file not found: {rel}. Use `ls` to see what exists."
    if p.is_dir():
        return f"error: {rel} is a directory, not a file. Use `ls` to list it."
    try:
        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return f"error: {rel} is not a UTF-8 text file (binary?)."

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]  # drop the trailing empty element from a final newline
    n = len(lines)
    start = args.get("start") or 1
    end = args.get("end") or n
    start = max(1, int(start))
    end = min(n, int(end))
    windowed = end - start + 1 > MAX_READ_LINES
    if windowed:
        end = start + MAX_READ_LINES - 1

    width = len(str(end)) if end else 1
    body = "\n".join(f"{i:>{width}}\t{lines[i - 1]}" for i in range(start, end + 1))
    header = f"{rel} (lines {start}-{end} of {n})"
    if windowed:
        header += f" — truncated to {MAX_READ_LINES} lines; pass start/end to read more"
    return f"{header}\n{body}" if body else f"{header}\n(empty)"


def write_file(args: dict, ctx: ToolContext) -> str:
    rel = args["path"]
    content = _recover_escaped_newlines(_unwrap_double_encoded(args.get("content", "")))
    p = _resolve(ctx, rel)
    dec = ctx.gate.authorize("write", path=str(p))
    if not dec.allowed:
        return f"error: {dec.reason}"
    p.parent.mkdir(parents=True, exist_ok=True)
    existed = p.exists()
    p.write_text(content, encoding="utf-8")
    nlines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
    verb = "overwrote" if existed else "created"
    return f"{verb} {rel} ({len(content)} bytes, {nlines} lines)"


def _is_own_repo_root(workspace: Path) -> bool:
    """True iff *workspace* is itself the root of a git repo.

    Gitignore filtering is only meaningful when the workspace OWNS the ignore rules. A jail workspace
    that is merely nested inside an outer repo (e.g. `<suite>/sandbox/`, which the suite's own
    `.gitignore` lists as `/sandbox/`) makes `git check-ignore` resolve against the ENCLOSING repo, so
    EVERY entry comes back "ignored" and `ls` blanks a populated directory. Scoping the filter to the
    workspace's own repo is the fix: outside one, we do not filter at all.
    """
    try:
        r = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return False
    if r.returncode != 0:
        return False
    top = r.stdout.strip()
    if not top:
        return False
    try:
        return Path(top).resolve() == workspace.resolve()
    except OSError:
        return False


def _ignored(path: Path, workspace: Path) -> bool:
    try:
        r = subprocess.run(
            ["git", "-C", str(workspace), "check-ignore", "-q", str(path)],
            capture_output=True,
        )
        return r.returncode == 0  # 0 => ignored; 1/128 => not ignored / not a repo
    except FileNotFoundError:
        return False


def ls(args: dict, ctx: ToolContext) -> str:
    rel = args.get("path", ".") or "."
    d = _resolve(ctx, rel)
    dec = ctx.gate.authorize("read", path=str(d))
    if not dec.allowed:
        return f"error: {dec.reason}"
    if not d.exists():
        return f"error: path not found: {rel}"
    if not d.is_dir():
        return f"error: {rel} is a file, not a directory. Use `read_file`."
    # Only honour .gitignore when the workspace is its OWN repo root — otherwise an enclosing repo's
    # rules blank the whole listing (see _is_own_repo_root).
    filter_ignored = _is_own_repo_root(ctx.workspace)
    entries = sorted(d.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower()))
    out = []
    for e in entries:
        if e.name == ".git":
            continue
        if filter_ignored and _ignored(e, ctx.workspace):
            continue
        out.append(f"{e.name}/" if e.is_dir() else e.name)
    # Header names the directory that was listed, workspace-relative ('.' at the root), so the model
    # can answer "where am I" from an ungated call alone.
    header = f"{_display_rel(ctx.workspace, d)}:"
    return f"{header}\n" + ("\n".join(out) if out else "(empty)")


SPECS = [
    ToolSpec(
        name="read_file",
        description="Read a UTF-8 text file. Returns the contents with line-number prefixes. "
        "Optional 1-based start/end to read a window.",
        schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace root."},
                "start": {"type": "integer", "description": "First line (1-based, optional)."},
                "end": {"type": "integer", "description": "Last line (1-based, optional)."},
            },
            "required": ["path"],
        },
        handler=read_file,
        risk_class="read",
    ),
    ToolSpec(
        name="write_file",
        description="Create or overwrite a whole file with the given content. Pass raw source — "
        "never wrap content in markdown fences (``` ```python…``` ```). "
        "For surgical changes to an existing file, prefer edit_file.",
        schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace root."},
                "content": {"type": "string", "description": "Raw file content to write — "
                            "no ``` markdown fences, no extra quoting."},
            },
            "required": ["path", "content"],
        },
        handler=write_file,
        risk_class="write",
    ),
    ToolSpec(
        name="ls",
        description="List one directory level (defaults to the workspace root). The first line is the "
        "listed directory relative to the workspace root ('.' at the root); directories end with "
        "'/'. Hides .git, and .gitignore entries when the workspace is its own git repo.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Directory, relative to root."}},
        },
        handler=ls,
        risk_class="read",
    ),
]
