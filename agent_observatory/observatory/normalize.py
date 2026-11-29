"""PURE parsers for agent_observatory (READ-ONLY).

Every file handle opened here is mode 'r'. No writes, no subprocesses, no I/O at
import time. These functions turn the on-disk artifacts the skills already produce
(log.md timestamped entries, workflow journal.jsonl + agent-<id>.jsonl transcripts)
into plain dicts that snapshot.build_snapshot() assembles into model.UnitOfWork cards.

Design notes (mapped to the audited deltas in CONTRACT.md):
  * D1  — workflow agent `label`/`phase` are NOT persisted. We derive a best-effort
          `label` from the FIRST user message in agent-<id>.jsonl, truncated to
          config.AGENT_LABEL_CAP. We never invent a `phase`.
  * D4  — verdicts (DECISION/QUESTION/BLOCKER/ESCALATE) are parsed ONLY on lines
          starting with `[` (real timestamped entries). The log header carries a
          legend line listing those same words; it must NOT be parsed as a verdict.

All parsers degrade gracefully: a missing file / bad line / garbage frontmatter
yields empty-but-well-shaped output rather than raising, so one bad unit never
crashes the board.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from . import config

# --- log.md verdict / entry index --------------------------------------------

# A real entry line: `[<iso-ts>] <name> (<role>): <text>`. We anchor on `^\[`
# (D4) so the header legend — which mentions DECISION:/QUESTION:/BLOCKER: in prose
# but does NOT start with `[` — is never parsed as an entry or a verdict.
_ENTRY_RE = re.compile(
    r"^\[(?P<ts>[^\]]+)\]\s*"          # [timestamp]
    r"(?P<name>[^()]*?)\s*"            # agent name (greedy-lazy up to the role paren)
    r"\((?P<role>[^)]*)\)\s*:\s*"      # (role):
    r"(?P<text>.*)$"                   # the one-liner
)

# Verdict prefixes, checked in this fixed order; the FIRST present wins.
_VERDICT_PREFIXES = ("DECISION:", "QUESTION:", "BLOCKER:", "ESCALATE:")
# The only valid sub-kinds after `DECISION:`. Anything else (e.g. a coder's
# "DECISION: build approach") is prose, not a verdict. REJECT is the SUPERVISOR's terminal-gate
# rejection (S7/engine C) — routed back to the coder exactly like NEEDS_FIX/FAIL; no gate role is
# restricted to a subset of these words by the parser, only by what its box tells it to type.
_DECISION_KINDS = frozenset({"PASS", "NEEDS_FIX", "FAIL", "REJECT"})


def index_log_md(path, *, verdict_roles: frozenset = frozenset({"auditor"})) -> dict:
    """Index a session log.md into entries + verdicts (D4-compliant).

    Returns:
        {
          "count": int,                              # number of ^[-anchored entries
          "entries": [ {"ts","role","name","text"} ],# parsed timestamped lines, in order
          "verdicts": [ {"kind","ts","role","index"} ],# one per ^[ line carrying a verdict
          "newest_coder_ts": Optional[str],
          "newest_auditor_ts": Optional[str],
          "latest_verdict": Optional[{"kind","ts"}], # the verdict with the newest ts
        }

    Only lines matching `^\\[` are considered (the header legend is ignored). A
    missing/unreadable file yields the empty-but-shaped result.

    `verdict_roles` is the set of lowercased role tokens whose lines may carry a verdict.
    Default is the pair behavior (`auditor` only); the crew engine passes its own gate-role
    set (auditor/tester/supervisor/…) so >2-role pipelines gate correctly. Coders echoing
    `DECISION:` are still never counted (they are not in the default set).
    """
    result = {
        "count": 0,
        "entries": [],
        "verdicts": [],
        "newest_coder_ts": None,
        "newest_auditor_ts": None,
        "latest_verdict": None,
    }
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw_lines = fh.readlines()
    except OSError:
        return result

    for raw in raw_lines:
        line = raw.rstrip("\n")
        if not line.startswith("["):
            continue  # D4: only timestamped entries; the legend never starts with '['
        m = _ENTRY_RE.match(line)
        if not m:
            # Looks like an entry (starts with '[') but didn't fully parse — still
            # count it as an entry for the "N log entries" tally, but we can't
            # extract role/ts reliably, so skip the structured derivations.
            result["count"] += 1
            continue

        ts = m.group("ts").strip()
        role = m.group("role").strip().lower()
        name = m.group("name").strip()
        text = m.group("text").strip()

        result["count"] += 1
        result["entries"].append(
            {"ts": ts, "role": role, "name": name, "text": text}
        )

        # newest-by-order ts per role (entries are appended newest-at-bottom, so a
        # later line in the file overwrites — i.e. the last one wins for that role).
        if role == "coder":
            result["newest_coder_ts"] = ts
        elif role == "auditor":
            result["newest_auditor_ts"] = ts

        # Verdicts are AUDITOR-only. Coders routinely echo verdict tokens in
        # decision/handoff/done lines (e.g. "DECISION: build approach", or
        # quoting the auditor's "done — auditor DECISION: PASS"). Those are not
        # verdicts: parsing them would mis-badge the card and could flip an
        # active unit into Needs-Fix above the auditor's real PASS. Gate on role
        # so latest_verdict.ts is also the auditor's line, not the coder echo.
        if role in verdict_roles:
            kind = _verdict_kind(text)
            if kind is not None:
                result["verdicts"].append({"kind": kind, "ts": ts})

    result["latest_verdict"] = _latest_verdict(result["verdicts"])
    return result


def _verdict_kind(text: str) -> Optional[str]:
    """Extract the verdict kind from an entry's text, or None.

    ANCHORED: a prefix only counts when the entry's text STARTS with it. Every real verdict —
    crew's and the train's own bin-script `emit()` alike (`manifest.py`/`conveyor_engine/runs.py`)
    — always writes its prefix as the very first thing in the text (`"DECISION: $kind — $reason"`,
    `"BLOCKER: $reason"`, ...), so this matches every real emission byte-for-byte. What it excludes
    is prose that merely MENTIONS one of these words mid-line (a coder describing a check, an
    operator quoting the grammar) — that must never be misread as a real verdict/blocker/question.

      * DECISION: -> the next whitespace-delimited word (e.g. PASS / NEEDS_FIX /
        FAIL). The trailing punctuation around it (e.g. a leading em-dash on the
        rest of the line) is not part of the token.
      * QUESTION:/BLOCKER:/ESCALATE: -> that literal word (QUESTION/BLOCKER/ESCALATE).
    """
    best_prefix = None
    for prefix in _VERDICT_PREFIXES:
        if text.startswith(prefix):
            best_prefix = prefix
            break
    if best_prefix is None:
        return None

    if best_prefix == "DECISION:":
        rest = text[len(best_prefix):].strip()
        if not rest:
            return None
        # next word — split on whitespace; strip surrounding punctuation noise.
        token = rest.split()[0]
        token = token.strip(".,;:—-").upper()
        # Validate the sub-kind: only PASS/NEEDS_FIX/FAIL/REJECT are real DECISIONs.
        # "DECISION: build approach" -> "BUILD" -> not valid -> no verdict.
        if token in _DECISION_KINDS:
            return token
        return None

    # QUESTION / BLOCKER / ESCALATE -> the prefix word without the trailing colon.
    return best_prefix[:-1]


def _latest_verdict(verdicts: list) -> Optional[dict]:
    """Return the verdict with the newest parseable ts, else the last in order.

    Uses model.parse_iso so ordering is robust to mixed offsets. Verdicts whose ts
    can't be parsed don't win on time but the list order is preserved as a tie-break.
    """
    if not verdicts:
        return None
    # Local import to avoid any import cycle at module load.
    from .model import parse_iso

    best = None
    best_dt = None
    for v in verdicts:
        dt = parse_iso(v.get("ts"))
        if best is None:
            best, best_dt = v, dt
            continue
        if dt is not None and (best_dt is None or dt >= best_dt):
            best, best_dt = v, dt
    return best


# --- workflow discovery + journal --------------------------------------------

def discover_workflows(projects_root) -> list:
    """Return every wf_* dir under <projects_root>/<uuid>/subagents/workflows/.

    A list of pathlib.Path (sorted for determinism). Tolerates a missing root and
    skips any uuid folder that lacks a subagents/workflows tree. Never raises.
    """
    root = Path(projects_root)
    found: list[Path] = []
    try:
        uuid_dirs = sorted(p for p in root.iterdir() if p.is_dir())
    except OSError:
        return found

    for uuid_dir in uuid_dirs:
        wf_root = uuid_dir / "subagents" / "workflows"
        try:
            if not wf_root.is_dir():
                continue
            for child in sorted(wf_root.iterdir()):
                try:
                    if child.is_dir() and child.name.startswith("wf_"):
                        found.append(child)
                except OSError:
                    continue
        except OSError:
            continue
    return found


def index_journal(wf_dir) -> dict:
    """Index a workflow's journal.jsonl into started/result agentId sets.

    Returns {"started": set[str], "result": set[str], "wf_id": str}. agentIds with
    no `result` line are in-flight (see model.derive_status_workflow). A missing or
    unreadable journal yields empty sets but the correct wf_id. Never raises.
    """
    wf_path = Path(wf_dir)
    out = {"started": set(), "result": set(), "wf_id": wf_path.name}

    journal = wf_path / "journal.jsonl"
    try:
        with open(journal, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return out

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue
        agent_id = obj.get("agentId")
        if not agent_id:
            continue
        kind = obj.get("type")
        if kind == "started":
            out["started"].add(agent_id)
        elif kind == "result":
            out["result"].add(agent_id)
    return out


# --- agent-<id>.jsonl tail ----------------------------------------------------

# An agent jsonl filename is agent-<id>.jsonl (the meta sidecar is agent-<id>.meta.json).
_AGENT_FILENAME_RE = re.compile(r"^agent-(?P<id>.+)\.jsonl$")


def tail_agent_jsonl(path) -> dict:
    """Summarise one agent-<id>.jsonl transcript (D1 best-effort label).

    Returns {"agentId","label","msgs","last_ts"}:
      * agentId  — taken from the file's lines if present, else parsed from the
                   filename (agent-<id>.jsonl).
      * label    — content of the FIRST user message, newlines collapsed to spaces,
                   truncated to config.AGENT_LABEL_CAP. "" if none found. (D1: the
                   only on-disk source for a label; `phase` is never invented.)
      * msgs     — number of parseable JSON lines.
      * last_ts  — `timestamp` of the LAST parseable line that carries one.

    A missing/unreadable file yields {"agentId": <from filename>, "label": "",
    "msgs": 0, "last_ts": None}. Never raises.
    """
    p = Path(path)
    out = {
        "agentId": _agent_id_from_name(p.name),
        "label": "",
        "msgs": 0,
        "last_ts": None,
    }

    try:
        with open(p, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return out

    label_found = False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(obj, dict):
            continue

        out["msgs"] += 1

        # agentId: prefer an explicit field on a line (overrides the filename guess).
        aid = obj.get("agentId")
        if aid and not out["agentId"]:
            out["agentId"] = aid

        # last_ts: last parseable line that has a timestamp wins.
        ts = obj.get("timestamp")
        if ts:
            out["last_ts"] = ts

        # label: first user message content only.
        if not label_found:
            content = _first_user_text(obj)
            if content is not None:
                out["label"] = _make_label(content)
                label_found = True

    return out


def _agent_id_from_name(name: str) -> str:
    """Best-effort agentId from an agent-<id>.jsonl filename ("" if it doesn't match)."""
    m = _AGENT_FILENAME_RE.match(name)
    return m.group("id") if m else ""


def _first_user_text(obj: dict) -> Optional[str]:
    """If obj is a user message turn, return its content as a plain string, else None.

    Handles both the observed shape (message.content is a str) and the
    Anthropic-message shape (content is a list of blocks, where text blocks have
    {"type":"text","text":...}). Returns None when this isn't a user message.
    """
    if obj.get("type") != "user":
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    if message.get("role") != "user":
        return None
    content = message.get("content")

    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "".join(parts) if parts else ""
    return None


def _make_label(text: str) -> str:
    """Collapse whitespace/newlines and truncate to config.AGENT_LABEL_CAP."""
    flat = " ".join(text.split())
    cap = config.AGENT_LABEL_CAP
    if cap is not None and cap >= 0 and len(flat) > cap:
        return flat[:cap]
    return flat
