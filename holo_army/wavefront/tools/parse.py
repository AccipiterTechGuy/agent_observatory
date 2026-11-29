"""The DUAL action parser (HA-0.3).

Two routes to the SAME registry, so the harness works whatever the served model can do:

  * **CEILING (JSON)** — native ``message.tool_calls`` (where the family has a real tool-call parser).
  * **FLOOR (TEXT)**  — a fenced ```` ```tool <name> ```` block with a ``key: value`` body. Always
    works, even on a model with no native tool support (mirrors aider's free-text scrape in
    ``editblock_coder.py``). Multi-line values continue on un-prefixed following lines.

    The floor is deliberately fence-OPTIONAL: the served local model routinely drops the
    ```` ```tool ```` fence entirely and emits just the bare tool name on its own line followed by
    ``key: value`` lines (e.g. ``read_file\npath: README.md``). When no fenced block parses, the
    floor re-scans the raw text for that un-fenced shape so the harness never loses a real call.

Both paths validate args against the tool's schema and produce a single human-readable *teaching*
error on a miss — never a raw stack trace (01_harness_anatomy.md §2). One tool per turn: the caller
takes the first action and reflects on any extras.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .registry import Registry, ToolSpec

# A ```tool fence. Group 1 = whatever trails `tool` on the fence line (may hold the name, or be
# empty); group 2 = the block body. The real local model emits the tool name THREE ways, so the
# name is resolved from the fence line OR the first body line (see _resolve_name):
#   ```tool read_file        ```tool                 ```tool
#   path: README.md          read_file               read_file: README.md
#   ```                      path: README.md         ```
#                            ```
_FENCE = re.compile(r"```tool[ \t]*([^\n]*)\r?\n(.*?)```", re.DOTALL)
# A "key: value" line opens a field; lines without a leading key continue the previous value.
_KEYLINE = re.compile(r"^([A-Za-z_]\w*):[ \t]?(.*)$")
# A bare identifier alone on a line (the un-fenced tool-name header the local model emits).
_BARE_NAME = re.compile(r"^[A-Za-z_]\w*$")


@dataclass
class Action:
    name: str
    arguments: dict
    source: str               # "json" | "text"
    raw: str = ""
    id: str | None = None
    error: str | None = None  # teaching string when the call is malformed/invalid
    extra_count: int = 0      # how many *additional* actions were in this reply (caller reflects)


def _parse_body(body: str) -> dict:
    args: dict[str, str] = {}
    cur: str | None = None
    for line in body.split("\n"):
        m = _KEYLINE.match(line)
        if m:
            cur = m.group(1)
            args[cur] = m.group(2)
        elif cur is not None:
            args[cur] += "\n" + line
    # Strip the single trailing newline that the closing fence leaves on the last value.
    for k, v in args.items():
        if v.endswith("\n"):
            v = v[:-1]
        args[k] = v.rstrip("\r")
    return args


def validate(spec: ToolSpec, args: dict) -> tuple[dict, str | None]:
    """Check required props, coerce simple scalar types. Returns (coerced_args, teaching_error)."""
    schema = spec.schema or {}
    props = schema.get("properties", {})
    required = schema.get("required", [])
    missing = [r for r in required if r not in args or args.get(r) in (None, "")]
    if missing:
        names = ", ".join(f"`{m}`" for m in missing)
        known = ", ".join(props) or "none"
        plural = "s" if len(missing) > 1 else ""
        return args, f"error: missing required argument{plural} {names} for `{spec.name}` (accepts: {known})"
    out = dict(args)
    for k, v in list(out.items()):
        t = props.get(k, {}).get("type") if isinstance(props.get(k), dict) else None
        if t == "integer" and isinstance(v, str) and v.strip().lstrip("-").isdigit():
            out[k] = int(v)
        elif t == "boolean" and isinstance(v, str):
            out[k] = v.strip().lower() in ("1", "true", "yes", "on")
    return out, None


def _unknown(name: str, registry: Registry, source: str, **kw) -> Action:
    avail = ", ".join(registry.names())
    return Action(name, {}, source, error=f"error: unknown tool `{name}` — available tools: {avail}", **kw)


def _first_required(spec: ToolSpec) -> str | None:
    req = (spec.schema or {}).get("required") or []
    return req[0] if req else None


def _resolve_name(fence_rest: str, body: str, registry: Registry):
    """Find the tool name across all three forms gemma emits.

    Returns (name, body_for_args, inline_value):
      * name on the fence line              -> (name, full body, None)
      * name on its OWN first body line     -> (name, body after that line, None)
      * 'name: value' first-key form        -> (name, body after that line, the inline value)
    `inline_value` (when set) fills the tool's first required arg if not otherwise given.
    Falls back to the model's best guess so an unknown-tool teaching error can be produced.
    """
    known = set(registry.names())
    fence_rest = fence_rest.strip()

    # (1) header form: name (or 'name: value') trails ```tool on the fence line.
    if fence_rest:
        head = fence_rest.split()[0]
        if head in known:
            return head, body, None
        if ":" in fence_rest:
            k, v = fence_rest.split(":", 1)
            if k.strip() in known:
                return k.strip(), body, v.strip()

    # (2)/(3) name (or 'name: value') is the first non-empty body line.
    lines = body.split("\n")
    idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if idx is not None:
        first = lines[idx].strip()
        rest = "\n".join(lines[idx + 1:])
        if first in known:                       # bare name on its own line
            return first, rest, None
        if ":" in first:                         # 'name: value' first-key form
            k, v = first.split(":", 1)
            if k.strip() in known:
                return k.strip(), rest, v.strip()

    # Fallback: surface the model's best guess (-> unknown-tool teaching error downstream).
    if fence_rest:
        return fence_rest.split()[0], body, None
    if idx is not None:
        return lines[idx].strip().split(":")[0].strip(), "\n".join(lines[idx + 1:]), None
    return None, body, None


def _build_text_action(name: str | None, body: str, inline: str | None,
                       registry: Registry, raw: str) -> Action:
    """Turn a resolved (name, body, inline) triple into a validated TEXT Action.

    `name is None` is the genuinely un-named block (teach the shape); an unknown name yields the
    unknown-tool teaching error. Neither path crashes — malformed blocks still teach.
    """
    if name is None:
        return Action("?", {}, "text", raw=raw,
            error="error: no tool named in the block — write the tool name on the line after "
                  "```tool, then `arg: value` lines.")
    spec = registry.get(name)
    if spec is None:
        return _unknown(name, registry, "text", raw=raw)
    parsed = _parse_body(body)
    if inline:  # 'name: value' form -> fill the first required arg if not already present
        key = _first_required(spec)
        if key and key not in parsed:
            parsed[key] = inline
    args, err = validate(spec, parsed)
    return Action(name, args, "text", raw=raw, error=err)


def _scrape_unfenced(text: str, registry: Registry) -> list[Action]:
    """Fence-OPTIONAL floor: recover blocks the model emitted WITHOUT a ```tool fence.

    The local model frequently drops the fence and writes just the tool name on its own line (bare,
    or ``name: value``) followed by ``key: value`` body lines. We walk the raw text line-by-line,
    open a block at any line whose first token is a KNOWN tool name, and consume the following
    ``key: value`` (and continuation) lines as its body until a blank line or the next name header.
    Only KNOWN names anchor a block, so ordinary prose is never mistaken for a call.
    """
    known = set(registry.names())
    lines = text.split("\n")
    actions: list[Action] = []
    i = 0
    n = len(lines)
    while i < n:
        stripped = lines[i].strip()
        name: str | None = None
        inline: str | None = None
        if _BARE_NAME.match(stripped) and stripped in known:        # bare "read_file"
            name = stripped
        elif ":" in stripped:                                        # "read_file: README.md"
            k, v = stripped.split(":", 1)
            if k.strip() in known:
                name, inline = k.strip(), v.strip()
        if name is None:
            i += 1
            continue
        # Gather the body: contiguous following lines that look like a key/value block.
        start = i
        j = i + 1
        body_lines: list[str] = []
        while j < n:
            ln = lines[j]
            if not ln.strip():                       # blank line closes the block
                break
            head = ln.strip().split(":", 1)[0].strip()
            if _KEYLINE.match(ln.strip()) and head in known:  # next tool name header — stop
                break
            if _KEYLINE.match(ln) or body_lines:     # key line, or continuation of one
                body_lines.append(ln)
                j += 1
                continue
            break
        raw = "\n".join(lines[start:j])
        actions.append(_build_text_action(name, "\n".join(body_lines), inline, registry, raw))
        i = j
    return actions


def parse_actions(reply, registry: Registry, native: bool = True) -> list[Action]:
    """Recover tool actions from a model Reply via the JSON ceiling or the TEXT floor."""
    actions: list[Action] = []

    # CEILING: native tool_calls (only when the route allows it AND the model used them).
    if native and getattr(reply, "tool_calls", None):
        for tc in reply.tool_calls:
            spec = registry.get(tc.name)
            if spec is None:
                actions.append(_unknown(tc.name, registry, "json", id=tc.id or None))
                continue
            if tc.parse_error:
                actions.append(Action(tc.name, {}, "json", id=tc.id or None, error=f"error: {tc.parse_error}"))
                continue
            args, err = validate(spec, dict(tc.arguments))
            actions.append(Action(tc.name, args, "json", id=tc.id or None, error=err))
    else:
        # FLOOR: scrape fenced ```tool blocks from the assistant text (always-works path).
        text = getattr(reply, "text", None) or ""
        for m in _FENCE.finditer(text):
            fence_rest, body, raw = m.group(1), m.group(2), m.group(0)
            name, body_for_args, inline = _resolve_name(fence_rest, body, registry)
            actions.append(_build_text_action(name, body_for_args, inline, registry, raw))
        # Fence-OPTIONAL fallback: the model dropped the fence. Re-scan for the bare-name shape.
        # Only runs when no usable fenced action was found, so we never double-count a fenced block.
        if not any(a.error is None for a in actions):
            unfenced = _scrape_unfenced(text, registry)
            if unfenced:
                actions = unfenced

    if actions:
        actions[0].extra_count = len(actions) - 1
    return actions
