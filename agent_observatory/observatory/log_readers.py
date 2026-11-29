"""log_readers.py — the ONE set of crew/train log.md readers (PURE, READ-ONLY).

Both engine families sense a turn the same way: they tail a run's ``log.md`` for a new entry,
a gate verdict, a supervisor directive/adjudication, a real ``BLOCKER:`` line, or a role's join.
That reader set used to exist TWICE — the originals in ``crew/sensing.py`` and a self-labelled
"COPY of the crew log readers" in ``conveyor_engine/sensing.py`` that had already DRIFTED at the
token layer (the train grew leading-token blocker/adjudication matching the crew copy never got).
This module is the single home; ``crew.sensing`` and ``conveyor_engine.sensing`` re-export from
here, so their public names are unchanged and drift is now impossible.

⚖ PURITY IS AN ENFORCED INVARIANT. These readers only ever ``open(..., "r")`` — no write, no
subprocess, no I/O at import time — exactly like the sibling :mod:`observatory.normalize` parser
this file sits beside. Living inside ``observatory/`` means the startup self-check
(:func:`runtime.guard._self_check_sources`, whose scanned set is app.py + observatory/ + api/ +
runtime/) now scans this module by AST on every boot and REFUSES to start the service if a reader
ever grows a real mutation. In ``crew/`` / ``conveyor_engine/`` that purity was only a convention;
here it is machine-checked. Keep every file handle mode ``"r"``.
"""
from __future__ import annotations

import re
from typing import Optional

from . import config, normalize

# --- verdict / entry readers (used by BOTH engines) --------------------------

def newest_entry_index(log_path) -> int:
    """Index of the newest parsed entry (-1 if none). The pointer baseline at GRANT."""
    idx = normalize.index_log_md(log_path)
    return len(idx["entries"]) - 1


def newest_verdict_after(log_path, verdict_roles: frozenset, pointer: int) -> Optional[dict]:
    """The newest verdict-bearing entry with position > pointer, else None.

    Scans the ordered entries (position == crew/train pointer basis), applying the strict verdict
    parser only to entries whose role is a gate role (``verdict_roles`` — crew: the gate tokens;
    train: auditor + supervisor). Returns ``{kind, ts, role, index, text}`` for the highest-index
    match.
    """
    idx = normalize.index_log_md(log_path, verdict_roles=verdict_roles)
    best = None
    for i, e in enumerate(idx["entries"]):
        if i <= pointer:
            continue
        if e["role"] in verdict_roles:
            kind = normalize._verdict_kind(e["text"])  # noqa: SLF001 (same codebase)
            if kind is not None:
                best = {"kind": kind, "ts": e["ts"], "role": e["role"],
                        "index": i, "text": e["text"]}
    return best


def newest_entry_after(log_path, pointer: int, *, roles: Optional[frozenset] = None) -> Optional[dict]:
    """The newest entry with position > pointer (optionally filtered to ``roles``).

    Used to detect that a role has SPOKEN since the grant — a progress note or its handoff alike.
    It is deliberately NOT the turn-done signal for a worker any more: see
    :func:`newest_done_after` and the WORKER HANDOFF GATE below."""
    idx = normalize.index_log_md(log_path)
    best = None
    for i, e in enumerate(idx["entries"]):
        if i <= pointer:
            continue
        if roles is not None and e["role"] not in roles:
            continue
        best = {"ts": e["ts"], "role": e["role"], "index": i, "text": e["text"]}
    return best


def entries_after(log_path, pointer: int, *, roles: Optional[frozenset] = None) -> list:
    """Every entry with position > pointer (optionally filtered to ``roles``), oldest first, as
    ``{ts, role, index, text}`` — :func:`newest_entry_after`'s whole list, not just its last."""
    idx = normalize.index_log_md(log_path)
    return [{"ts": e["ts"], "role": e["role"], "index": i, "text": e["text"]}
            for i, e in enumerate(idx["entries"])
            if i > pointer and (roles is None or e["role"] in roles)]


# --- worker handoff gate (leading-token only — never a mid-prose mention) -----

#: The reserved WORKER HANDOFF token, the worker mirror of a gate's ``DECISION:``. Emitted by
#: ``bin/<role> done "<summary>"``. Like ``BLOCKER:`` / ``DECISION:`` it counts ONLY as the
#: LEADING token of an entry — NEVER as a substring in prose.
_DONE_TOKEN = "DONE:"


def is_done_entry(text: str) -> bool:
    """True iff ``text`` is a real worker handoff — the reserved token as its LEADING token.

    WHY THIS GATE EXISTS (live, 2026-07-17, crew 2026-07-17_0002, preset S1): the engines used to
    treat ANY new log entry from the acting worker as "turn done", so a coder's mid-work PROGRESS
    note ("…Now implementing.") advanced the pipeline and lazy-spawned the auditor against a clean
    tree. Gate roles (``DECISION:``) and the planner (its PLAN file) already had an explicit
    handoff; workers were the one class of role with neither a token nor a deliverable gate. Now a
    worker's turn completes ONLY on an explicit status change, exactly like every other role.

    ANCHORED, for the same reason :func:`is_blocker_entry` is: a progress note that MENTIONS the
    grammar mid-sentence ("…I will post DONE: when the suite is green") is prose, not a handoff,
    and must never advance the queue. ``normalize`` already strips the entry text, so a plain
    ``startswith`` (with an ``lstrip`` guard) is the whole rule."""
    return (text or "").lstrip().startswith(_DONE_TOKEN)


def newest_done_after(log_path, pointer: int, *, roles: Optional[frozenset] = None) -> Optional[dict]:
    """The newest real ``DONE:`` handoff entry with position > pointer, else None.

    The WORKER mirror of :func:`newest_verdict_after`: same pointer basis, same
    highest-index-wins rule, same optional ``roles`` filter — but keyed on the anchored
    ``DONE:`` token (:func:`is_done_entry`) instead of the verdict grammar. This is the ONLY
    signal that completes a non-gate role's turn. Read-only."""
    idx = normalize.index_log_md(log_path)
    best = None
    for i, e in enumerate(idx["entries"]):
        if i <= pointer:
            continue
        if roles is not None and e["role"] not in roles:
            continue
        if is_done_entry(e["text"]):
            best = {"ts": e["ts"], "role": e["role"], "index": i, "text": e["text"]}
    return best


def join_status(log_path, tokens) -> dict:
    """token -> joined(bool), from any ``joined`` line that role posted."""
    idx = normalize.index_log_md(log_path)
    joined = {t: False for t in tokens}
    for e in idx["entries"]:
        r = e["role"]
        if r in joined and "joined" in e["text"].lower():
            joined[r] = True
    return joined


# --- supervisor directives (crew Engine B relay) -----------------------------

#: A supervisor directive: ``DIRECTIVE: @<role-token> <task>`` (Engine B relay).
_DIRECTIVE_RE = re.compile(r"DIRECTIVE:\s*@(?P<to>[A-Za-z0-9:_#.-]+)\s+(?P<task>.+)$")


def parse_directives(log_path, after: int, *, by_role: Optional[str] = None) -> list:
    """Supervisor directives in entries with position > after (Engine B).

    Returns [{to, task, index, ts, from_role}] for each ``DIRECTIVE: @<role> <task>`` line,
    optionally restricted to those authored by ``by_role`` (e.g. 'supervisor')."""
    idx = normalize.index_log_md(log_path)
    out = []
    for i, e in enumerate(idx["entries"]):
        if i <= after:
            continue
        if by_role is not None and e["role"] != by_role:
            continue
        m = _DIRECTIVE_RE.search(e["text"])
        if m:
            out.append({"to": m.group("to").strip().lower(),
                        "task": m.group("task").strip(),
                        "index": i, "ts": e["ts"], "from_role": e["role"]})
    return out


# --- blocker gate (leading-token only — never a mid-prose mention) -----------

#: The reserved halt token. It counts ONLY as the LEADING token of an entry (``BLOCKER: …``,
#: exactly what ``bin/<role> blocker`` emits) — NEVER as a substring in prose.
_BLOCKER_TOKEN = "BLOCKER:"


def is_blocker_entry(text: str) -> bool:
    """True iff ``text`` is a real blocker line — the reserved token as its LEADING token.

    The engine's blocker gate must fire on ``BLOCKER: cannot build`` but NOT on a prose entry
    that merely MENTIONS the reserved keyword mid-sentence (``…avoided writing BLOCKER: in a
    log…``). ``engine_a._scan_blocker``'s substring test (``"BLOCKER:" in text``) false-triggered
    on exactly such a mention and froze a live crew (supervisor note, 2026-07-05 18:52); leading-
    token matching is the fix. ``normalize`` already strips the entry text, so a plain
    ``startswith`` (with an ``lstrip`` guard) is the whole rule."""
    return text.lstrip().startswith(_BLOCKER_TOKEN)


def scan_blocker_entry(log_path, pointer: int, *,
                       exclude_roles: frozenset = frozenset()) -> Optional[dict]:
    """First real ``BLOCKER:`` entry after ``pointer`` as ``{"index", "text"}``, else None.

    ``exclude_roles`` skips entries from those role tokens (the train's switched-out first
    coder, whose lines must route nothing once coder 2 has taken the run over).

    The INDEX matters (T4a.2): the SU adjudication window must open AT THE BLOCKER — an
    eager SU that rules before the engine reacts (seen live, run 2026-07-06_0002: ruling at
    :31, engine's adjudication turn at :36) files its ruling BETWEEN the blocker and the
    engine's prompt; granting from the blocker index makes that ruling visible instead of
    waiting forever for a duplicate. Read-only."""
    data = normalize.index_log_md(log_path)
    for i, e in enumerate(data["entries"]):
        if i > pointer and e["role"] not in exclude_roles and is_blocker_entry(e["text"]):
            return {"index": i, "text": e["text"]}
    return None


def scan_blocker(log_path, pointer: int) -> Optional[str]:
    """The text of the first real ``BLOCKER:`` line from ANY role after ``pointer``, else None.

    A blocker from anyone during a turn stops the run (terminal ⛔). Adapted from
    ``engine_a._scan_blocker`` but with the substring match REPLACED by :func:`is_blocker_entry`
    (leading-token only) — a prose mention never halts. Thin text-only wrapper over
    :func:`scan_blocker_entry` (kept for callers that don't need the index). Read-only."""
    hit = scan_blocker_entry(log_path, pointer)
    return None if hit is None else hit["text"]


# --- supervisor adjudication (train T4a — leading-token only) -----------------

#: The reserved SU adjudication token (T4a). Like ``BLOCKER:`` it counts ONLY as the LEADING
#: token of an entry — exactly what ``bin/supervisor blocker-real`` / ``blocker-overruled`` /
#: ``blocker-hold`` emit — NEVER as a mid-prose mention. The kind must be one of the three
#: ruling words: REAL (the run cannot succeed), OVERRULED (the blocker is false, continue) or
#: HOLD (it is real, but an operator ruling can clear it — the run waits for the operator).
_ADJUDICATION_RE = re.compile(r"^ADJUDICATION:\s*(REAL|OVERRULED|HOLD)\b")

#: The role a HOLD sends the operator's ruling to, as ``blocker-hold --to CO|SU`` writes it:
#: ``ADJUDICATION: HOLD (ruling goes to SU) — <question>``. Absent → the coder (CO).
_HOLD_TARGET_RE = re.compile(r"^ADJUDICATION:\s*HOLD\s*\(ruling goes to (CO|SU)\)")


def parse_adjudication(text: str) -> Optional[str]:
    """``"REAL"`` / ``"OVERRULED"`` / ``"HOLD"`` iff ``text`` is a real adjudication line, else
    ``None``.

    Same leading-token rule as :func:`is_blocker_entry`: ``ADJUDICATION: REAL — <why>`` parses;
    a prose entry that merely MENTIONS the token mid-sentence never does. Any other kind word
    (``ADJUDICATION: MAYBE``) is prose too — the engine's fail-safe treats it as no ruling."""
    m = _ADJUDICATION_RE.match((text or "").lstrip())
    return m.group(1) if m else None


def hold_target(text: str) -> str:
    """The role (``"CO"`` | ``"SU"``) a HOLD ruling names for the operator's ruling; ``"CO"``
    when the line names none (the default of ``blocker-hold`` without ``--to``)."""
    m = _HOLD_TARGET_RE.match((text or "").lstrip())
    return m.group(1) if m else "CO"


#: Everything up to the question in a HOLD line: the token, the optional target and the dash.
_HOLD_HEAD_RE = re.compile(r"^ADJUDICATION:\s*HOLD\s*(?:\(ruling goes to (?:CO|SU)\))?\s*[—–:-]*\s*")


def hold_question(text: str) -> str:
    """The QUESTION a HOLD line asks the operator (``"…HOLD (ruling goes to SU) — <q>"`` → ``<q>``);
    the whole stripped text when it is not a HOLD line."""
    t = (text or "").strip()
    return _HOLD_HEAD_RE.sub("", t, count=1).strip() or t


def scan_adjudication(log_path, pointer: int, *, role: str = "supervisor") -> Optional[dict]:
    """The first SUPERVISOR adjudication entry after ``pointer`` — ``{kind, text, index}``.

    Only the supervisor holds the lever: a perfectly-shaped ``ADJUDICATION:`` line from any
    other role is ignored (the bin subcommands are supervisor-only, but a coder could hand-type
    one via ``log`` — it must not parse). Read-only, like :func:`scan_blocker`."""
    data = normalize.index_log_md(log_path)
    for i, e in enumerate(data["entries"]):
        if i <= pointer or e["role"] != role:
            continue
        kind = parse_adjudication(e["text"])
        if kind is not None:
            return {"kind": kind, "text": e["text"], "index": i}
    return None


# --- operator rulings (train HOLD — leading-token only) -----------------------

#: The OPERATOR's ruling token. It counts ONLY as the LEADING token of an entry from the
#: ``operator`` role — what ``bin/train --role operator … log "OPERATOR RULING …"`` and
#: ``trainctl rule`` write — so a role quoting an earlier ruling never resumes a held run.
_RULING_TOKEN = "OPERATOR RULING"
_OPERATOR_ROLE = "operator"


def is_operator_ruling(text: str) -> bool:
    """True iff ``text`` is a real operator ruling — the reserved token as its LEADING token."""
    return (text or "").lstrip().startswith(_RULING_TOKEN)


def operator_rulings_after(log_path, pointer: int, *, role: str = _OPERATOR_ROLE) -> list:
    """Every ``OPERATOR RULING`` entry from the ``operator`` role after ``pointer``, oldest
    first, as ``{index, ts, text}`` — ``[]`` when none. Read-only."""
    data = normalize.index_log_md(log_path)
    out = []
    for i, e in enumerate(data["entries"]):
        if i <= pointer or e["role"] != role or not is_operator_ruling(e["text"]):
            continue
        out.append({"index": i, "ts": e["ts"], "text": e["text"]})
    return out


#: An OPERATOR-addressed question: ``QUESTION: OPERATOR: <q>`` (``bin/<role> question --operator``,
#: or the prefix typed by hand). Leading-token only, like every reserved token here.
_OPERATOR_QUESTION_RE = re.compile(r"^QUESTION:\s*OPERATOR:\s*")
#: The run's own seats — only they ask (the operator answers; the engine never asks). ``coder2``
#: is the train's optional SECOND CODER, which takes the run over after a coder switch.
_ASKING_ROLES = frozenset({"coder", "auditor", "supervisor", "coder2"})


def is_operator_question(text: str) -> bool:
    """True iff ``text`` is a ``QUESTION:`` addressed to the OPERATOR (its text starts
    ``OPERATOR:``). An ordinary ``QUESTION:`` is False and keeps its ordinary routing."""
    return bool(_OPERATOR_QUESTION_RE.match((text or "").lstrip()))


def operator_question_text(text: str) -> str:
    """What an operator question asks (``"QUESTION: OPERATOR: <q>"`` → ``<q>``)."""
    t = (text or "").strip()
    return _OPERATOR_QUESTION_RE.sub("", t, count=1).strip() or t


def scan_operator_question(log_path, pointer: int, *,
                           exclude_roles: frozenset = frozenset()) -> Optional[dict]:
    """The first operator-addressed QUESTION from a run seat after ``pointer`` as
    ``{index, role, text}``, else None. ``exclude_roles`` as :func:`scan_blocker_entry`.
    Read-only."""
    data = normalize.index_log_md(log_path)
    for i, e in enumerate(data["entries"]):
        if (i > pointer and e["role"] in _ASKING_ROLES and e["role"] not in exclude_roles
                and is_operator_question(e["text"])):
            return {"index": i, "role": e["role"], "text": e["text"]}
    return None


# --- coder switch (train second coder — leading-token only) -------------------

#: The train's CODER SWITCH token: the run hands its coder step to the optional SECOND CODER
#: (CO2). Written by ``bin/auditor switch-coder "<reason>"`` or the operator's ``trainctl
#: switch-coder``; it counts ONLY as the LEADING token of an entry from one of
#: :data:`_SWITCH_ROLES`, so a coder quoting it (or prose mentioning it) never switches a run.
_SWITCH_TOKEN = "CODER SWITCH:"
_SWITCH_ROLES = frozenset({"auditor", "operator"})


def scan_coder_switch(log_path, pointer: int = -1) -> Optional[dict]:
    """The FIRST ``CODER SWITCH:`` entry from the auditor or the operator after ``pointer`` as
    ``{index, ts, role, reason, text}``, else None. A run switches once: only the first counts.
    Read-only."""
    data = normalize.index_log_md(log_path)
    for i, e in enumerate(data["entries"]):
        if i <= pointer or e["role"] not in _SWITCH_ROLES:
            continue
        t = (e["text"] or "").lstrip()
        if t.startswith(_SWITCH_TOKEN):
            return {"index": i, "ts": e["ts"], "role": e["role"],
                    "reason": t[len(_SWITCH_TOKEN):].strip(), "text": e["text"]}
    return None


# --- raw tail (crew API status panel) ----------------------------------------

def log_tail(log_path, n: int = 25) -> list:
    """Last n raw lines of the crew log (for the API status panel). Read-only."""
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []
    return [ln.rstrip("\n") for ln in lines[-n:]]
