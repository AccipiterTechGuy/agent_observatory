"""manifest.py — the ONLY crew file writer.

Owns every write under config.CREW_RUNS_DIR/<crew_id>/: crew.md (atomic, locked),
log.md (append-only, locked), inbox/<token>/, briefing_<token>.md, crew_env.sh, and the
self-contained per-role helper scripts bin/crew + bin/<token>.

Lives in the unscanned `crew/` package (sibling of observatory/), so these writes are
legal. Every path is resolved and asserted under the crew root — a `..`/absolute escape
raises (the compensating guard for crew/ being outside the AST self-check).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import yaml

from common import atomic as _atomic   # os.replace, retried while a reader holds the file (Windows)
from common import role_cli
from observatory import config
from observatory.platform import make_file_lock
from .models import CrewState, role_token, ROLE_TITLES, FORMING, RUNNING, BLOCKED, ABORTED

# Statuses that mean "this crew is still driving its panes" — mirrors
# loop_engine.ownership.LIVE_CREW_STATUSES (that module cannot import crew at load time, so it
# keeps its own literal copy; this is the source of truth the live index is built from).
LIVE_STATUSES = frozenset({FORMING, RUNNING, BLOCKED})

_CREW_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _root() -> Path:
    return Path(config.CREW_RUNS_DIR)


def crew_dir(crew_id: str) -> Path:
    """Resolved crew dir, asserted under the crew root. Raises on a bad/escaping id."""
    cid = str(crew_id or "").strip()
    if not cid or not _CREW_ID_RE.match(cid):
        raise ValueError(f"unsafe crew_id: {crew_id!r}")
    root = _root().resolve()
    d = (root / cid).resolve()
    d.relative_to(root)  # raises ValueError if it escapes the root
    return d


def _safe(crew_id: str, *parts: str) -> Path:
    """A path under the crew dir, asserted contained (no `..`/absolute escape)."""
    base = crew_dir(crew_id).resolve()
    p = base.joinpath(*parts).resolve()
    p.relative_to(base)
    return p


def log_path(crew_id: str) -> Path:
    return _safe(crew_id, "log.md")


def crew_md_path(crew_id: str) -> Path:
    return _safe(crew_id, "crew.md")


def list_crews() -> list[str]:
    try:
        return sorted(p.name for p in _root().iterdir()
                      if p.is_dir() and (p / "crew.md").is_file())
    except OSError:
        return []


@contextmanager
def with_lock(crew_id: str):
    """Per-crew advisory lock on .crew.lock, guarding crew.md RMW + log append.

    The lock implementation comes from the ONE platform dispatch (train card W4) — POSIX
    ``flock`` on Linux/macOS — so this module no longer imports ``fcntl`` at module scope
    and therefore imports on win32.
    """
    d = crew_dir(crew_id)
    d.mkdir(parents=True, exist_ok=True)
    lock_file = _safe(crew_id, ".crew.lock")
    fh = open(lock_file, "w")
    try:
        with make_file_lock().hold(fh):
            yield
    finally:
        fh.close()


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


# --- crew.md round-trip ------------------------------------------------------

def write_crew_md(state: CrewState) -> None:
    """Atomically (tmp + os.replace) rewrite crew.md. Caller holds with_lock()."""
    state.updated_at = _now_iso()
    fm = state.to_frontmatter()
    body = (
        "---\n"
        + yaml.safe_dump(fm, sort_keys=False, allow_unicode=True, default_flow_style=False)
        + "---\n\n"
        + f"# crew {state.crew_id} — {state.preset} ({state.engine})\n"
        + f"goal: {state.goal}\n"
    )
    path = crew_md_path(state.crew_id)
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(body, encoding="utf-8")
    _atomic.replace(tmp, path)
    # Every status transition passes through here (create/forming/running/blocked/done/aborted,
    # every engine — a/b/c/r all end a transition in write_crew_md), so this is the single choke
    # point that keeps the live index in sync: never a separate thing callers must remember to
    # update. Best-effort — an index hiccup must never break a crew.md write.
    _update_live_index(state.crew_id, live=state.status in LIVE_STATUSES)


def read_crew_md(crew_id: str) -> Optional[CrewState]:
    try:
        text = crew_md_path(crew_id).read_text(encoding="utf-8")
    except OSError:
        return None
    block = _frontmatter(text)
    if block is None:
        return None
    try:
        fm = yaml.safe_load(block)
    except yaml.YAMLError:
        return None
    if not isinstance(fm, dict):
        return None
    return CrewState.from_frontmatter(fm)


def _frontmatter(text: str) -> Optional[str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    body = []
    for ln in lines[1:]:
        if ln.rstrip() == "---":   # column 0 only: an indented "---" is goal text, not the fence
            return "\n".join(body)
        body.append(ln)
    return None


# --- live-crew index ----------------------------------------------------------
# The O(196-dead-crews) scan `list_states()` does on every ownership check is the residual idle-CPU
# cost this index removes: a live crew is almost always 0-1, so the ownership guard only needs to
# know WHICH ids to open, not every id on disk. Written from the single choke point (write_crew_md)
# so it can never drift from crew.md without a crash in between — and a crash is covered by the
# mandatory startup rebuild (rebuild_live_index), never by trusting this file blindly.
#
# THE RULE: never miss a live crew. A STALE entry (a dead crew still listed) is the safe direction —
# read_crew_md on it just returns a non-live status, dropped by the caller's status filter. A
# MISSING entry for a crew that IS live would silently un-own its panes, so this file is never the
# only source of truth: read_live_index() returns None (not []) on any missing/corrupt read, and
# every caller must treat None as "fall back to a full scan", never as "no live crews".

def _live_index_path() -> Path:
    return _root() / ".live_index.json"


def _live_index_lock_path() -> Path:
    return _root() / ".live_index.lock"


@contextmanager
def _live_index_lock():
    """Serializes read-modify-write of the index across concurrently-transitioning crews.

    A distinct lock from with_lock()'s per-crew .crew.lock: the index is shared across every
    crew, so two different crews finishing a transition at the same instant must not race and
    lose one of their updates.
    """
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    fh = open(_live_index_lock_path(), "w")
    try:
        with make_file_lock().hold(fh):
            yield
    finally:
        fh.close()


def read_live_index() -> Optional[list]:
    """Live crew ids, or None if the file is missing/corrupt.

    None is a distinct signal from an empty list: an empty list means "no crew is live right
    now" (a real, common state); None means "this file cannot be trusted" and the caller must
    fall back to a full scan rather than concluding nothing is live.
    """
    try:
        text = _live_index_path().read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    ids = data.get("crew_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return None
    return [str(cid) for cid in ids]


def write_live_index(ids) -> None:
    """Atomically overwrite the index with exactly `ids`. Caller holds `_live_index_lock()`."""
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    path = _live_index_path()
    tmp = path.with_suffix(".json.tmp")
    body = json.dumps({"crew_ids": sorted(set(str(cid) for cid in ids)),
                       "written_at": _now_iso()})
    tmp.write_text(body, encoding="utf-8")
    _atomic.replace(tmp, path)


def _update_live_index(crew_id: str, *, live: bool) -> None:
    """Add/remove one crew id from the index. Best-effort: an index hiccup must never fail a
    crew.md write, so any OSError here is swallowed — the next startup rebuild self-heals it."""
    try:
        with _live_index_lock():
            current = read_live_index()
            ids = set(current) if current is not None else set()
            if live:
                ids.add(crew_id)
            else:
                ids.discard(crew_id)
            write_live_index(ids)
    except OSError:
        pass


def rebuild_live_index(*, live_pane_ids=None) -> tuple:
    """Full O(all-crews) scan — the ONE place that cost is acceptable: once at boot, and again
    (request-scoped) from the ⟳ Restart obs button's unstick path.

    Reconstructs the index from what is actually on disk, so a crash that left the index stale
    (or a first boot where it never existed) never leaves a live crew unlisted. Every other read
    path is O(live) after this runs once.

    GHOST-RECONCILE: a crew claiming a LIVE status (FORMING/RUNNING/BLOCKED) whose engine died
    mid-run (an obs restart/crash) without writing a terminal status is stuck live forever unless
    something notices its panes are gone. `ptyd` OUTLIVES an obs restart — a genuinely-live
    crew's panes are still open in ptyd after one — so when the caller passes `live_pane_ids`
    (ptyd's current session ids), a live crew whose recorded panes are ALL absent from that set
    is reconciled to ABORTED right here (write_crew_md drops it from the index via the same
    choke point every other status transition uses) instead of being re-added to the rebuilt
    index. Same pattern as `conveyor_engine.runs.mark_orphaned` (train, driver-pid dead).

    THE TWO SAFETY GUARDS (never touch a live crew):
      1. `live_pane_ids is None` (ptyd unreachable/down) reconciles NOTHING — an unknown ptyd
         state must never be read as "no panes are alive". The caller passes None on a ptyd
         fetch failure, a real (possibly empty) set otherwise.
      2. A live crew with NO recorded panes yet (mid-spawn, lazy-spawn engines) is never
         reconciled — "no panes recorded" means "not spawned yet", not "all panes died".
    Only a crew that HAS recorded panes AND none of them are in `live_pane_ids` is a ghost.

    Returns `(ids, ghost_count)`: `ids` is the rebuilt live-crew id list (same contract as
    before this card); `ghost_count` is how many crews were reconciled this call (0 when
    `live_pane_ids` is None or nothing needed reconciling).
    """
    ids = []
    ghosts = 0
    for cid in list_crews():
        st = read_crew_md(cid)
        if st is None or st.status not in LIVE_STATUSES:
            continue
        if live_pane_ids is not None:                       # ptyd reachable → ground-truth check
            panes = {getattr(m, "pane_id", None) or None for m in st.members.values()}
            panes.discard(None)
            if panes and not (panes & set(live_pane_ids)):  # HAS panes, NONE alive → GHOST
                st.status = ABORTED                          # reconcile to terminal
                with with_lock(cid):
                    write_crew_md(st)                        # write_crew_md drops it from the index
                ghosts += 1
                continue
        ids.append(cid)
    with _live_index_lock():
        write_live_index(ids)
    return ids, ghosts


# --- log.md (append-only) ----------------------------------------------------

def _log_header(state: CrewState) -> str:
    return (
        f"# crew {state.crew_id} log — append-only\n"
        "# entry shape: [<iso-ts>] <name> (<role>): <text>\n"
        "# verdicts (gate roles): DECISION: PASS|NEEDS_FIX|FAIL|REJECT — <reason> · "
        "BLOCKER: <why> · QUESTION: <q>\n"
    )


def append_log(crew_id: str, name: str, role_tok: str, text: str) -> None:
    """Append one engine/system audit line in the exact entry shape (under the lock)."""
    line = f"[{_now_iso()}] {name} ({role_tok}): {text}\n"
    path = log_path(crew_id)
    with with_lock(crew_id):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)


def put_inbox(crew_id: str, to_role: str, from_role: str, text: str) -> Path:
    # _safe() asserts containment under the crew dir, so a bad to_role can't escape
    box = _safe(crew_id, "inbox", str(to_role))
    box.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now().astimezone().strftime("%Y%m%dT%H%M%S")
    f = box / f"{ts}__from_{from_role}.md"
    f.write_text(text, encoding="utf-8")
    return f


# --- emitted helper scripts (crew_env.sh + bin/crew + bin/<token>) -----------

# The real dispatcher is the ONE shared, stdlib-only ``common/role_cli.py`` (also the train's),
# frozen into each crew's ``bin/lib/``. It reads its context from flags baked by the per-role
# launchers, so it works from ANY fresh shell with no environment — the key robustness property
# for AI agents whose env does not persist across tool-call shells. Appends take ``.crew.lock``
# through ``observatory.platform.make_file_lock`` and always emit the exact
# `[iso] name (role): text` shape normalize._ENTRY_RE parses. (The retired bash dispatcher lives
# on only as a parity fixture: tests/fixtures/bash_role_dispatchers/.)


def write_crew_cli(state: CrewState) -> None:
    """Emit bin/crew (the bare dispatcher) + bin/<token> launchers with baked context.

    Each launcher is a ``#!/bin/sh`` script (plus ``bin/<token>.cmd`` on Windows) that runs the
    dispatcher frozen into ``bin/lib/`` (:mod:`common.role_cli`). A role that comes AFTER the
    planner also gets ``--work-order <plan>`` baked in: that is what makes its ``status`` serve
    the PLAN and REDACT the goal (plan-file contract §3 — the original goal text is not fed to
    those roles, and `status` is the channel that would otherwise keep feeding it, every turn).
    """
    from . import roles as roles_mod
    bindir = _safe(state.crew_id, "bin")
    bindir.mkdir(parents=True, exist_ok=True)
    cd = crew_dir(state.crew_id)
    script = role_cli.install_lib(bindir)
    role_cli.write_launcher(bindir / "crew", script=script, kind="crew")
    for code, m in state.members.items():
        tok = role_token(code)
        name = m.name or ROLE_TITLES.get(code.split("#", 1)[0], tok)
        # A jailed local soldier (briefing:"lean") sees ONLY /workspace — the host crew_dir does
        # NOT exist in its namespace, nor does the observatory's venv. Its launcher (reached via
        # the read-only bind at /workspace/.crew/bin, §4.2) runs the dispatcher copy through that
        # bind, points it at the IN-JAIL state bind (/workspace/.crew/state), and execs the first
        # Python the jail can see (role_cli.interpreter(jailed=True)). The host engine never execs a local
        # soldier's launcher (the soldier runs it in-jail), so this divergence is local-only.
        lean = config.CREW_RUNTIME_POLICY.get(
            getattr(m, "runtime", "") or "", {}).get("briefing") == "lean"
        crew_path = "/workspace/.crew" if lean else str(cd)
        # The plan is this role's goal from the planner's handoff on — addressed, like everything
        # else in its launcher, at the path THIS role can actually see (in-jail for a lean soldier).
        flags = [("--dir", crew_path + "/state" if lean else crew_path), ("--code", code),
                 ("--role", tok), ("--name", _shq(name))]
        if roles_mod.is_after_plan(code, state):
            flags.append(("--work-order", str(roles_mod.plan_path(
                crew_path + "/state" if lean else cd, jail=lean))))
        role_cli.write_launcher(
            bindir / tok, kind="crew", flags=flags,
            script=(f"{crew_path}/bin/{role_cli.LIB_DIR}/{role_cli.SCRIPT_NAME}" if lean
                    else script),
            python=role_cli.interpreter(jailed=lean))


def write_crew_env(state: CrewState) -> Path:
    """Emit crew_env.sh for SHELL panes (persistent shells): cd workspace + PATH + env."""
    cd = crew_dir(state.crew_id)
    env = (
        "# crew_env.sh (generated) — source me in a shell pane: `source crew_env.sh`\n"
        f'export CREW_ID="{state.crew_id}"\n'
        f'export CREW_DIR="{cd}"\n'
        f'export CREW_WORKSPACE="{state.workspace}"\n'
        f'export PATH="{cd}/bin:$PATH"\n'
        f'cd "{state.workspace}" 2>/dev/null || true\n'
    )
    p = _safe(state.crew_id, "crew_env.sh")
    p.write_text(env, encoding="utf-8")
    return p


def _shq(s: str) -> str:
    return str(s).replace('"', '').replace("'", "").replace("$", "").replace("`", "")


# --- per-run coder scratch memory --------------------------------------------
# The WORKER HANDOFF GATE gives log.md a single job for a worker: the final `DONE:` handoff.
# That leaves the coder with nowhere to keep running notes across a long turn — so the engine
# provisions one, per run, per coder slot. It is SCRATCH MEMORY ONLY: never a deliverable, never
# committed, never read by a gate, and DELETED when the run closes (see `clear_coder_notes`).
# Provisioned EMPTY so an agent can tell "the engine made me a scratchpad" from "someone left a
# file here"; never overwritten on a re-run, so an idempotent init_crew cannot eat live notes.

def coder_notes_name(code: str) -> str:
    """The notes filename for one coder slot: ``coder_notes.md``, or ``coder_notes_CO2.md``
    for a multi-coder preset's disambiguated ``CO#2`` slot."""
    return "coder_notes.md" if "#" not in code else f"coder_notes_{code.replace('#', '')}.md"


def coder_notes_paths(state: CrewState) -> list:
    """Absolute path of every coder slot's notes file, in `order`."""
    return [_safe(state.crew_id, coder_notes_name(c))
            for c in state.order if c.split("#", 1)[0] == "CO"]


def init_coder_notes(state: CrewState) -> None:
    """Create each coder slot's EMPTY notes file (idempotent — existing notes are kept)."""
    for p in coder_notes_paths(state):
        if not p.exists():
            p.write_text("", encoding="utf-8")


def clear_coder_notes(state: CrewState) -> list:
    """Delete every coder notes file for this crew. Returns the names removed.

    Called at run close (DONE cleanup / ABORT). Scratch memory does not outlive its run: it is
    per-run context, and a stale file would silently become the next crew's "memory"."""
    removed = []
    for p in coder_notes_paths(state):
        try:
            if p.exists():
                p.unlink()
                removed.append(p.name)
        except OSError:  # a locked/vanished scratch file must never break run teardown
            pass
    return removed


# --- full crew bootstrap -----------------------------------------------------

def init_crew(state: CrewState) -> None:
    """Create the crew dir tree + all artifacts. Idempotent (safe to re-run)."""
    from . import roles as roles_mod
    cd = crew_dir(state.crew_id)
    cd.mkdir(parents=True, exist_ok=True)
    with with_lock(state.crew_id):
        # inbox dirs per role token
        for code in state.order:
            (_safe(state.crew_id, "inbox", role_token(code))).mkdir(parents=True, exist_ok=True)
        # log.md header (only if new/empty)
        lp = log_path(state.crew_id)
        if not lp.exists() or lp.stat().st_size == 0:
            lp.write_text(_log_header(state), encoding="utf-8")
        # crew.md
        write_crew_md(state)
        # helper scripts
        write_crew_cli(state)
        write_crew_env(state)
        # per-coder scratch memory (empty; cleared at run close)
        init_coder_notes(state)
        # per-role briefing files
        for code in state.order:
            tok = role_token(code)
            bp = _safe(state.crew_id, f"briefing_{tok}.md")
            member = state.members.get(code)
            runtime = (getattr(member, "runtime", "") or "") if member else ""
            bp.write_text(
                roles_mod.render_briefing(code, state, str(cd), runtime=runtime),
                encoding="utf-8")
