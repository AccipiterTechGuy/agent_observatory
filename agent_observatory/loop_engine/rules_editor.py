"""The Settings rules editor — read the DEFINED rules for the UI, and write operator edits back.

The three Markdown files under ``rules/`` remain the SOURCE OF TRUTH. This module never converts them
into some other store; it edits them in place and the loader re-reads them.

WHY LINE-LEVEL EDITING, NOT YAML ROUND-TRIPPING. Parsing a block with ``yaml.safe_load`` and dumping
it back would silently delete every comment in it — and those comments are the rules' most valuable
content (each one records the incident that shaped the pattern, e.g. why bare '429' is forbidden).
So a write here locates the exact lines it must change and touches only those. Everything else in the
file — prose, tables, comments, key order, quoting style — is preserved byte for byte.

Safety model is UNCHANGED by anything here: the send-word allowlist lives in operator_settings and is
not editable through this surface. The worst an edited rule can do is match more or less text; it can
never introduce a new capability, because ``action`` is still validated against ACTION_ALLOWLIST by
the loader.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Optional

import yaml

from common import atomic as _atomic

from .models import ACTION_ALLOWLIST, compile_match_patterns
from .patterns import (ALWAYS_BLOCKING_FILE, ERROR_FILE, LIMIT_FILE, RULES_DIR,
                       _extract_yaml_blocks, load_ruleset)
from .state_store import state_dir

log = logging.getLogger(__name__)

# bucket key -> (filename, human label). The bucket is part of a rule's identity in the UI.
BUCKETS: dict[str, tuple[str, str]] = {
    "always_blocking": (ALWAYS_BLOCKING_FILE, "Always blocking"),
    "limits": (LIMIT_FILE, "Limits"),
    "errors": (ERROR_FILE, "Errors"),
}

_FENCE_BLOCK_RE = re.compile(r"(?P<open>```ya?ml[^\n]*\n)(?P<body>.*?)(?P<close>\n```)",
                             re.DOTALL | re.IGNORECASE)


class RulesEditError(ValueError):
    """A rejected edit — the caller turns this into a 400 with the message."""


def revision_path() -> Path:
    return state_dir() / "rules_revision.json"


def read_revision() -> int:
    try:
        return int(json.loads(revision_path().read_text(encoding="utf-8")).get("revision") or 0)
    except (OSError, ValueError, AttributeError):
        return 0


def bump_revision() -> int:
    """Advance the rules revision. Drives hot-reload and the UI's optimistic-concurrency check."""
    nxt = read_revision() + 1
    d = state_dir()
    try:
        d.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".rules_rev.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"revision": nxt}, fh)
        _atomic.replace(tmp, revision_path())
    except OSError as exc:
        log.warning("loop_engine: cannot persist rules revision (%s)", exc)
    return nxt


def rules_signature(rules_dir: Optional[Path] = None) -> tuple:
    """A cheap value that CHANGES whenever the ruleset should be reloaded.

    Covers both edit paths: through this API (revision) and a human editing the .md in an editor
    (mtime + size), so a hand edit hot-reloads too.
    """
    d = rules_dir or RULES_DIR
    parts: list = [read_revision()]
    for fname, _label in BUCKETS.values():
        try:
            st = (d / fname).stat()
            parts.append((fname, int(st.st_mtime_ns), st.st_size))
        except OSError:
            parts.append((fname, 0, 0))
    return tuple(parts)


# ── read side (what the Settings section renders) ─────────────────────────────────────────────────
def list_rules(rules_dir: Optional[Path] = None) -> dict:
    """The DEFINED rule list for the UI: name, category, patterns, action/schedule, enabled."""
    rs = load_ruleset(rules_dir)
    out: dict = {"revision": read_revision(), "buckets": []}
    for key, (fname, label) in BUCKETS.items():
        bucket_rules = getattr(rs, key)
        out["buckets"].append({
            "key": key, "file": fname, "label": label,
            "rules": [{
                "name": r.name,
                "bucket": key,
                "category": r.category,
                "severity": r.severity,
                "action": r.action,
                "enabled": r.enabled,
                "regex": r.regex,
                "match_mode": r.match_mode,
                "match": list(r.match),
                "retry_schedule": list(r.retry_schedule),
                "safety_buffer_minutes": r.safety_buffer_minutes,
                "sends": r.sends,
                "message": r.message,
            } for r in bucket_rules],
        })
    out["total"] = rs.total
    return out


# ── write side ────────────────────────────────────────────────────────────────────────────────────
def _rule_file(bucket: str, rules_dir: Optional[Path] = None) -> Path:
    if bucket not in BUCKETS:
        raise RulesEditError(f"unknown bucket {bucket!r}")
    return (rules_dir or RULES_DIR) / BUCKETS[bucket][0]


def _yaml_quote(value: str) -> str:
    """A YAML single-quoted scalar. Single-quoted style has NO escape sequences, so a regex's
    backslashes survive verbatim — the only quoting that is safe for pattern text."""
    return "'" + str(value).replace("'", "''") + "'"


def _blocks_with_spans(text: str) -> list[tuple[int, int, str]]:
    """(body_start, body_end, body) for every fenced yaml block, in document order."""
    return [(m.start("body"), m.end("body"), m.group("body"))
            for m in _FENCE_BLOCK_RE.finditer(text)]


def _find_rule_block(text: str, rule_name: str) -> tuple[int, int, list[str]]:
    """Locate the block defining ``rule_name`` → (start, end, its lines). Raises if absent."""
    for start, end, body in _blocks_with_spans(text):
        try:
            doc = yaml.safe_load(body)
        except yaml.YAMLError:
            continue
        items = doc if isinstance(doc, list) else [doc]
        for item in items:
            if isinstance(item, dict) and str(item.get("name") or "").strip() == rule_name:
                return start, end, body.split("\n")
    raise RulesEditError(f"rule {rule_name!r} not found")


def _match_item_lines(lines: list[str]) -> tuple[list[int], int, str]:
    """The block's ``match:`` list → (item line indices, insert-after index, item indent).

    COMMENTS AND BLANKS ARE SKIPPED, not treated as the end of the list. The rule files interleave
    comments with patterns deliberately — each one records why that pattern has the shape it does —
    so a scanner that stopped at the first comment would see an empty list. The returned indices are
    the real item lines only, in the same order :func:`list_rules` reports them, which is what makes
    the UI's pattern index meaningful.
    """
    key = next((i for i, ln in enumerate(lines)
                if re.match(r"^\s*(?:-\s+)?match:\s*(?:#.*)?$", ln)), None)
    if key is None:
        raise RulesEditError("rule has no editable `match:` list (inline form is not supported)")
    items: list[int] = []
    indent: Optional[str] = None
    last_seen = key
    for i in range(key + 1, len(lines)):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            continue                                   # interleaved comment / blank — keep scanning
        m = re.match(r"^(\s*)-\s", lines[i])
        if not m:
            break                                      # a sibling key ends the list
        if indent is None:
            indent = m.group(1)
        elif m.group(1) != indent:
            break                                      # a nested list ends ours
        items.append(i)
        last_seen = i
    if indent is None or not items:
        raise RulesEditError("rule's `match:` list is empty")
    return items, last_seen, indent


def _set_scalar_key(lines: list[str], key: str, raw_value: str) -> list[str]:
    """Set ``key: value`` at the rule's top-level indent, replacing an existing line or inserting
    right after ``name:`` so the file keeps a stable, readable key order."""
    name_i = next((i for i, ln in enumerate(lines) if re.match(r"^\s*(?:-\s+)?name:\s*\S", ln)), None)
    if name_i is None:
        raise RulesEditError("rule block has no `name:` line")
    indent = re.match(r"^(\s*)(?:-\s+)?", lines[name_i]).group(1)
    if lines[name_i].lstrip().startswith("- "):
        indent += "  "                     # list form: sibling keys sit under the "- "
    existing = next((i for i, ln in enumerate(lines)
                     if re.match(rf"^{re.escape(indent)}{re.escape(key)}:\s", ln)), None)
    new_line = f"{indent}{key}: {raw_value}"
    if existing is not None:
        lines[existing] = new_line
    else:
        lines.insert(name_i + 1, new_line)
    return lines


def _validate_pattern(pattern: str, is_regex: bool) -> str:
    p = str(pattern or "").strip()
    if not p:
        raise RulesEditError("pattern is empty")
    if len(p) > 500:
        raise RulesEditError("pattern is too long (max 500 chars)")
    if is_regex:
        try:
            compile_match_patterns((p,), True)
        except re.error as exc:
            raise RulesEditError(f"invalid regex: {exc}") from exc
    return p


def _write_back(path: Path, text: str, start: int, end: int, lines: list[str]) -> None:
    """Splice edited block lines back into the file and write atomically."""
    updated = text[:start] + "\n".join(lines) + text[end:]
    d = path.parent
    fd, tmp = tempfile.mkstemp(dir=str(d), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(updated)
            fh.flush()
            os.fsync(fh.fileno())
        _atomic.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _apply(bucket: str, rule_name: str, mutate, rules_dir: Optional[Path] = None) -> dict:
    """Load the file, run ``mutate(lines)``, validate the result RE-PARSES, write, bump revision.

    The re-parse is the safety net: if an edit would make the loader warn-and-skip the rule (which
    would silently disable it), the write is rejected and the file is left untouched.
    """
    path = _rule_file(bucket, rules_dir)
    text = path.read_text(encoding="utf-8")
    start, end, lines = _find_rule_block(text, rule_name)
    new_lines = mutate(list(lines))
    body = "\n".join(new_lines)
    try:
        doc = yaml.safe_load(body)
    except yaml.YAMLError as exc:
        raise RulesEditError(f"edit produced invalid YAML: {exc}") from exc
    items = doc if isinstance(doc, list) else [doc]
    item = next((d for d in items
                 if isinstance(d, dict) and str(d.get("name") or "").strip() == rule_name), None)
    if item is None:
        raise RulesEditError("edit would remove the rule's definition")
    if not item.get("match"):
        raise RulesEditError("a rule must keep at least one pattern — disable it instead of "
                             "removing its last pattern")
    if str(item.get("action") or "") not in ACTION_ALLOWLIST:
        raise RulesEditError(f"action {item.get('action')!r} is not in the action allowlist")
    if item.get("regex"):
        try:
            compile_match_patterns(tuple(str(m) for m in item["match"]), True)
        except re.error as exc:
            raise RulesEditError(f"invalid regex after edit: {exc}") from exc
    _write_back(path, text, start, end, new_lines)
    revision = bump_revision()
    log.info("loop_engine: rules edit applied to %s/%s (revision %d)", bucket, rule_name, revision)
    return {"ok": True, "revision": revision, "rule": rule_name, "bucket": bucket}


def add_pattern(bucket: str, rule_name: str, pattern: str,
                rules_dir: Optional[Path] = None) -> dict:
    """Append one pattern to a rule's ``match:`` list."""
    def mutate(lines: list[str]) -> list[str]:
        _items, last_seen, indent = _match_item_lines(lines)
        is_regex = _block_is_regex(lines)
        lines.insert(last_seen + 1, f"{indent}- {_yaml_quote(_validate_pattern(pattern, is_regex))}")
        return lines
    return _apply(bucket, rule_name, mutate, rules_dir)


def edit_pattern(bucket: str, rule_name: str, index: int, pattern: str,
                 rules_dir: Optional[Path] = None) -> dict:
    """Replace the pattern at ``index`` (0-based, as listed by :func:`list_rules`)."""
    def mutate(lines: list[str]) -> list[str]:
        items, _last, indent = _match_item_lines(lines)
        if not (0 <= index < len(items)):
            raise RulesEditError(f"pattern index {index} out of range")
        is_regex = _block_is_regex(lines)
        lines[items[index]] = f"{indent}- {_yaml_quote(_validate_pattern(pattern, is_regex))}"
        return lines
    return _apply(bucket, rule_name, mutate, rules_dir)


def remove_pattern(bucket: str, rule_name: str, index: int,
                   rules_dir: Optional[Path] = None) -> dict:
    """Delete the pattern at ``index``. Refuses to delete the last one (disable the rule instead)."""
    def mutate(lines: list[str]) -> list[str]:
        items, _last, _indent = _match_item_lines(lines)
        if not (0 <= index < len(items)):
            raise RulesEditError(f"pattern index {index} out of range")
        del lines[items[index]]
        return lines
    return _apply(bucket, rule_name, mutate, rules_dir)


def set_enabled(bucket: str, rule_name: str, enabled: bool,
                rules_dir: Optional[Path] = None) -> dict:
    """Switch a rule on/off without deleting it (writes ``enabled: true|false``)."""
    def mutate(lines: list[str]) -> list[str]:
        return _set_scalar_key(lines, "enabled", "true" if enabled else "false")
    return _apply(bucket, rule_name, mutate, rules_dir)


def _block_is_regex(lines: list[str]) -> bool:
    return any(re.match(r"^\s*(?:-\s+)?regex:\s*(?:true|yes|on)\s*$", ln, re.IGNORECASE)
               for ln in lines)
