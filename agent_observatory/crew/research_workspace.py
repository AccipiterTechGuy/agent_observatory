"""research_workspace.py — the deliverable session dir for research crews (R1/R2).

Unlike workspace.py (a git worktree for code crews), a research crew's shared dir holds ONLY
the deliverables: STATUS.txt + one folder per researcher slot + synthesis/. It is minted under
config.RESEARCH_MAIN_DIR (`Research_main/`, gitignored runtime output — like crew_runs/) as
`<topic-slug>_research_<YYYY-MM-DD>_<HHMMSS>/`, ALWAYS a fresh dir. Orchestration artifacts
(log.md, bin shims, briefing files, crew.md) stay in crew_runs/<id>/ exactly as for every crew.

STATUS.txt is the restart-durable completion signal (R1 spec §4): the ENGINE writes the file
exactly once here (scaffold) and never edits rows afterwards; each AGENT flips only its own
row's status word (single-writer-per-row — no engine/agent write races). The engine re-parses
on every poll; a malformed file never advances a phase (engine keeps its last-good parse and
falls back to the idle net).

Safety mirrors arena.prepare_box: the minted dir must realpath-resolve UNDER
RESEARCH_MAIN_DIR; rollback() deletes ONLY a dir that still contains exactly the untouched
scaffold (never after an agent may have written). Never raises out of rollback().
"""
from __future__ import annotations

import datetime as _dt
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from observatory import config

log = logging.getLogger("observatory.research")

# Row statuses an agent may set. The engine itself never writes a row after scaffold.
STATUSES = ("PENDING", "DONE", "ERROR")

# `<slot>  <KIND>  <folder>  <STATUS>` — \s+ separators (agents may rewrite spacing),
# fields contain no spaces, trailing whitespace/CRLF tolerated. Parsed BY SLOT ID, so row
# order doesn't matter either.
_ROW_RE = re.compile(
    r"^(?P<slot>\d+|S)\s+(?P<kind>RESEARCH|SYNTH)\s+(?P<folder>\S+)\s+"
    r"(?P<status>PENDING|DONE|ERROR)\s*$")
_HEADER_RE = re.compile(r"^(?P<key>[A-Z]+)\s+(?P<value>.*\S)\s*$")
_SEP_PREFIX = "---"


@dataclass
class ResearchPlan:
    """Field-compatible with workspace.WorkspacePlan (path/branch/is_worktree/repo_root/
    base_ref/note) so create()'s downstream state/rollback plumbing treats it like a plain-dir
    workspace — plus the research-specific maps the briefing layer and EngineR read."""
    path: str
    slug: str
    branch: str = ""
    is_worktree: bool = False
    repo_root: str = ""
    base_ref: str = ""
    note: str = "research"
    folders: dict = field(default_factory=dict)   # role code -> folder name ("RS#1" -> "1_claude")
    slots: dict = field(default_factory=dict)     # slot id  -> folder name ("1" -> "1_claude", "S" -> "synthesis")


# --- naming ------------------------------------------------------------------

def slugify(goal: str) -> str:
    """Topic slug from the FIRST line of the goal: lowercase, non-alphanumeric runs -> '-',
    trimmed, capped at RESEARCH_SLUG_MAX. Falls back to 'topic' so the dir name never
    degenerates."""
    first = (goal or "").strip().splitlines()[0] if (goal or "").strip() else ""
    s = re.sub(r"[^a-z0-9]+", "-", first.lower()).strip("-")
    s = s[: config.RESEARCH_SLUG_MAX].rstrip("-")
    return s or "topic"


def slot_of(code: str) -> str:
    """STATUS.txt slot id for a role code: RS#1 -> '1', RS -> '1', SY -> 'S'."""
    base = code.split("#", 1)[0].upper()
    if base == "SY":
        return "S"
    return code.split("#", 1)[1] if "#" in code else "1"


def folder_of(code: str, runtime: str) -> str:
    """Output folder for a role: researchers get '<slot>_<runtime>', the synthesis output
    (row S) is always 'synthesis' regardless of who performs it (R8: the last researcher, agent ②; R9: SY)."""
    if code.split("#", 1)[0].upper() == "SY":
        return "synthesis"
    return f"{slot_of(code)}_{runtime}"


def status_path(session_dir) -> Path:
    return Path(session_dir) / config.RESEARCH_STATUS_FILE


# --- scaffold ----------------------------------------------------------------

def _scaffold_text(session_name: str, topic: str, crew_id: str, created_iso: str,
                   researcher_rows: list) -> str:
    """researcher_rows: ordered [(slot, folder)] for the RESEARCH rows; the S/SYNTH row is
    always appended (R1 has it too — its performer is the last researcher, agent ②)."""
    lines = [
        f"SESSION  {session_name}",
        f"TOPIC    {topic}",
        f"CREW     {crew_id}",
        f"CREATED  {created_iso}",
        f"SLOTS    {len(researcher_rows)}",
        "--- agents: flip your own row PENDING -> DONE, touch nothing else ---",
    ]
    for slot, folder in researcher_rows:
        lines.append(f"{slot}  RESEARCH  {folder}  PENDING")
    lines.append("S  SYNTH     synthesis  PENDING")
    return "\n".join(lines) + "\n"


def prepare(crew_id: str, goal: str, researchers: dict,
            now: Optional[_dt.datetime] = None) -> ResearchPlan:
    """Mint the session dir + per-slot folders + STATUS.txt. `researchers` is the ORDERED
    {role_code: runtime} map for the RS roles only (RS#1 first). Raises on a containment
    violation or filesystem error — create() catches and rolls back."""
    root = Path(config.RESEARCH_MAIN_DIR)
    root.mkdir(parents=True, exist_ok=True)
    root_resolved = root.resolve()

    slug = slugify(goal)
    now = now or _dt.datetime.now().astimezone()
    base_name = f"{slug}_research_{now.strftime('%Y-%m-%d_%H%M%S')}"
    name = base_name
    n = 1
    while (root / name).exists():           # seconds make this ~impossible; belt anyway
        n += 1
        name = f"{base_name}-{n}"
    session = root / name
    # Containment guard (mirrors arena.prepare_box): the dir we are about to create must
    # resolve UNDER the research root — refuses traversal/symlink tricks in any component.
    if not (session.parent.resolve() / session.name).is_relative_to(root_resolved):
        raise RuntimeError(f"research session {session} escapes {root_resolved}")

    session.mkdir(parents=False, exist_ok=False)
    rows = []
    folders: dict = {}
    slots: dict = {}
    for code, runtime in researchers.items():
        slot, folder = slot_of(code), folder_of(code, runtime)
        (session / folder).mkdir()
        rows.append((slot, folder))
        folders[code] = folder
        slots[slot] = folder
    (session / "synthesis").mkdir()
    slots["S"] = "synthesis"

    topic = (goal or "").strip().splitlines()[0] if (goal or "").strip() else ""
    status_path(session).write_text(
        _scaffold_text(name, topic, crew_id, now.isoformat(timespec="seconds"), rows),
        encoding="utf-8")
    log.info("research session minted: %s (crew %s)", session, crew_id)
    return ResearchPlan(path=str(session), slug=slug, folders=folders, slots=slots)


def rollback(plan: ResearchPlan) -> None:
    """Delete the session dir ONLY if it still contains exactly the untouched scaffold
    (STATUS.txt + the empty slot folders). After an agent may have written anything, the dir
    is left in place — research output is never destroyed. Never raises."""
    try:
        session = Path(plan.path)
        if not session.is_dir():
            return
        expected_dirs = set(plan.slots.values())
        for entry in session.iterdir():
            if entry.name == config.RESEARCH_STATUS_FILE and entry.is_file():
                continue
            if entry.name in expected_dirs and entry.is_dir() and not any(entry.iterdir()):
                continue
            log.warning("research rollback: %s not an untouched scaffold (found %s) — keeping",
                        session, entry.name)
            return
        for entry in session.iterdir():
            if entry.is_dir():
                entry.rmdir()
            else:
                entry.unlink()
        session.rmdir()
        log.info("research rollback: removed untouched scaffold %s", session)
    except Exception as exc:  # noqa: BLE001 — rollback must never mask the create() error
        log.warning("research rollback failed for %s (%s) — leaving in place",
                    getattr(plan, "path", "?"), exc)


# --- STATUS.txt read side (the engine's poll) ---------------------------------

def parse_status(text: str) -> Optional[dict]:
    """Parse STATUS.txt -> {"header": {...}, "rows": {slot: {"kind","folder","status"}}}.
    Returns None if ANY non-blank line after the separator fails the row grammar, or a slot
    id repeats — the engine then keeps its last-good parse (R1 spec §4)."""
    header: dict = {}
    rows: dict = {}
    in_rows = False
    for raw in (text or "").splitlines():
        line = raw.rstrip("\r")
        if not line.strip():
            continue
        if not in_rows:
            if line.startswith(_SEP_PREFIX):
                in_rows = True
                continue
            m = _HEADER_RE.match(line)
            if m:
                header[m.group("key")] = m.group("value")
            continue
        m = _ROW_RE.match(line)
        if not m or m.group("slot") in rows:
            return None
        rows[m.group("slot")] = {"kind": m.group("kind"), "folder": m.group("folder"),
                                 "status": m.group("status")}
    if not in_rows:
        return None
    return {"header": header, "rows": rows}


def validate_status(parsed: Optional[dict], expected: dict) -> bool:
    """True iff the parse holds EXACTLY the expected rows: `expected` = {slot: (kind, folder)}
    from the scaffold. Agents may only have changed status words; anything else (missing row,
    extra row, edited kind/folder) fails validation."""
    if not parsed:
        return False
    rows = parsed.get("rows") or {}
    if set(rows) != set(expected):
        return False
    for slot, (kind, folder) in expected.items():
        r = rows[slot]
        if r["kind"] != kind or r["folder"] != folder or r["status"] not in STATUSES:
            return False
    return True


def expected_rows(plan_slots: dict) -> dict:
    """The validation map {slot: (kind, folder)} from a plan's slots (or the re-derived map
    after an engine restart: slot_of/folder_of over state.order + member runtimes)."""
    out = {}
    for slot, folder in plan_slots.items():
        out[slot] = ("SYNTH" if slot == "S" else "RESEARCH", folder)
    return out
