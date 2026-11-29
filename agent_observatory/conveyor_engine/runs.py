"""runs.py — the train's per-departure run directory (COPY-adapt of crew/manifest.py).

Every departure gets a run dir ``train_runs/<YYYY-MM-DD_NNNN>/`` at the SUITE root
(gitignored, mirrors ``crew_runs/``). It holds the coordination artifacts that live OUTSIDE
the worktree so the branch stays clean:

* ``log.md`` — the append-only crew log, SAME entry shape the crew uses so
  ``observatory.normalize.index_log_md`` parses it as-is (``[iso] name (role): text`` +
  ``DECISION:``/``BLOCKER:``/``QUESTION:`` verdict lines).
* ``run.json`` — the run manifest: card slug, run_id, workspace, the sealed roles/loadout,
  timestamps, status.
* ``bin/<role>`` — self-contained helper scripts (``join`` / ``log`` / ``verdict`` …) each
  agent runs from ANY fresh shell (context baked into the launcher), lock-atomic appends in
  the exact shape the parser reads (``common/role_cli.py``, shared with the crew).

⚖ SEPARATION CONTRACT: this is a COPY of the crew bin-script materialization, adapted — never
an import of ``crew``. (The role-command dispatcher both of them install is the one shared
``common/role_cli.py``; only the run layout around it is copied.) The role→token map is duplicated here (SU/CO/AU only — the train has
one crew shape) so ``auditor`` verdicts parse under ``normalize.index_log_md``'s default gate.
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import re
from pathlib import Path
from typing import Optional

from common import role_cli
from common.atomic import atomic_write_json
from observatory import config
from observatory.platform import make_file_lock

#: The train's three fixed roles + their canonical log tokens (COPY of the crew tokens for
#: SU/CO/AU only — the token the agent writes after ``(role):`` and the parser reads back).
ROLE_KEYS = ("SU", "CO", "AU")
ROLE_TOKEN = {"SU": "supervisor", "CO": "coder", "AU": "auditor", "CO2": "coder2"}
ROLE_TITLE = {"SU": "Supervisor", "CO": "Coder", "AU": "Auditor", "CO2": "Coder 2"}
#: Every SEAT a run's pane can sit in: the three roles plus the OPTIONAL second coder (``CO2``,
#: spawned only after an auditor/operator ``CODER SWITCH``). ``CO`` stays the logical pipeline
#: step; the coder SEAT is ``CO`` until a switch and ``CO2`` after. Everything that enumerates a
#: run's PANES (stop, autoclose, the landing gate, the pane badge) walks the seats, so a CO2 pane
#: is stopped, closed, held for and badged like any other. ``ROLE_KEYS`` stays three.
SEAT_KEYS = ROLE_KEYS + ("CO2",)

#: A run id is ``<YYYY-MM-DD>_<NNNN>`` (mirrors the crew id shape).
_RUN_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{4,}$")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _main_suite_root() -> Path:
    """The MAIN checkout's suite root, even when running from a git WORKTREE (T3-note fix).

    A worktree's ``.git`` is a FILE (``gitdir: <main>/.git/worktrees/<name>``); the main
    checkout's ``.git`` is a DIRECTORY. Run artifacts must OUTLIVE worktrees — the maiden
    run's logs died with a reaped crew worktree because ``SUITE_ROOT`` followed it."""
    root = Path(config.SUITE_ROOT)
    marker = root / ".git"
    if marker.is_file():
        try:
            line = marker.read_text(encoding="utf-8").strip()
        except OSError:
            return root
        if line.startswith("gitdir:"):
            gd = Path(line.split(":", 1)[1].strip())     # <main>/.git/worktrees/<name>
            for anc in gd.parents:
                if anc.name == ".git":
                    return anc.parent
    return root


def _runs_root() -> Path:
    """Root of the train run dirs — ``train_runs/`` at the MAIN suite root (env-overridable).

    Mirrors ``config.CREW_RUNS_DIR``'s ``OBSERVATORY_CREW_RUNS_DIR`` door so tests point it
    at a tmp dir; defaults under :func:`_main_suite_root` so a worktree-launched engine
    still writes artifacts that survive the worktree."""
    return Path(os.environ.get("OBSERVATORY_TRAIN_RUNS_DIR", str(_main_suite_root() / "train_runs")))


def _today() -> str:
    return _dt.datetime.now().astimezone().strftime("%Y-%m-%d")


def _now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def run_dir(run_id: str) -> Path:
    """Resolved run dir, asserted UNDER the runs root (a bad/escaping id raises)."""
    rid = str(run_id or "").strip()
    if not rid or not _SAFE_ID_RE.match(rid):
        raise ValueError(f"unsafe run_id: {run_id!r}")
    root = _runs_root().resolve()
    d = (root / rid).resolve()
    d.relative_to(root)   # ValueError if it escapes the root
    return d


def new_run_id() -> str:
    """Mint AND RESERVE ``<today>_<NNNN>`` — the next free number today (mirrors crew
    ``_new_crew_id``).

    The run dir is created with an EXCLUSIVE ``mkdir`` before the id is returned, so two lanes
    departing in the same autofeed tick (two threads, or a ``--live`` process beside the
    observatory) can never be handed the same id: the loser of a race sees ``FileExistsError``
    and takes the next number. A caller whose departure is refused before the run exists hands
    the id back with :func:`release_run_id` (the empty dir is removed)."""
    today = _today()
    root = _runs_root()
    root.mkdir(parents=True, exist_ok=True)
    try:
        nums = [int(p.name.split("_", 1)[1]) for p in root.iterdir()
                if p.is_dir() and p.name.startswith(today) and _RUN_ID_RE.match(p.name)]
    except OSError:
        nums = []
    n = max(nums, default=0) + 1
    while True:
        rid = f"{today}_{n:04d}"
        try:
            (root / rid).mkdir()
            return rid
        except FileExistsError:
            n += 1


def peek_next_run_id() -> str:
    """The id :func:`new_run_id` would mint next — WITHOUT reserving it (the dry-run preview)."""
    today = _today()
    try:
        nums = [int(p.name.split("_", 1)[1]) for p in _runs_root().iterdir()
                if p.is_dir() and p.name.startswith(today) and _RUN_ID_RE.match(p.name)]
    except OSError:
        nums = []
    return f"{today}_{max(nums, default=0) + 1:04d}"


def release_run_id(run_id: str) -> bool:
    """Hand back a reserved id whose departure never happened: remove its run dir IFF empty.

    True iff the dir was removed. A dir with anything in it (a run that got as far as
    :func:`prepare_run`) is never touched."""
    try:
        run_dir(run_id).rmdir()
        return True
    except (OSError, ValueError):
        return False


def log_path(run_id: str) -> Path:
    return run_dir(run_id) / "log.md"


# ------------------------------------------------------------------ T4-STOP marker
def stop_marker_path(run_id: str) -> Path:
    """The ``.stop`` marker a ⏹ STOP writes into a run dir to abort its loop.

    File-based ON PURPOSE: the loop runs in ``asyncio.to_thread`` (or a wholly separate
    ``python -m conveyor_engine --live`` PROCESS), so the STOP endpoint can't reach it with
    an in-memory flag. A cheap ``.stop`` file the loop's ``abort_check`` stats each poll
    crosses that boundary — the ONE mechanism that works for both drivers."""
    return run_dir(run_id) / ".stop"


def request_stop(run_id: str, reason: str = "") -> Path:
    """Write the ``.stop`` marker so the run's loop aborts on its next poll. Idempotent.

    ``reason`` is the operator-stop verdict text; the loop reads it back (:func:`stop_reason`)
    so BOTH writers of the terminal ⛔ — the STOP endpoint and the loop's own abort — mirror
    the SAME verdict onto the card, so whichever wins the race leaves identical text (no clobber)."""
    p = stop_marker_path(run_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text((reason or "").strip() + "\n", encoding="utf-8")
    return p


def stop_requested(run_id: str) -> bool:
    """True iff a ⏹ STOP marker exists for ``run_id`` (the loop's ``abort_check``)."""
    try:
        return stop_marker_path(run_id).is_file()
    except (OSError, ValueError):
        return False


def stop_reason(run_id: str) -> str:
    """The operator-stop verdict recorded in the ``.stop`` marker, or ``""`` if absent/empty."""
    try:
        return stop_marker_path(run_id).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def request_clear(run_id: str) -> Path:
    """Write the ``.clear`` marker — a ⏹ Stop & CLEAR: once the run's loop has exited, every
    pane it recorded is closed (:mod:`conveyor_engine.departure`). The STOP endpoint closes the
    panes recorded when it runs; this catches one recorded AFTER, e.g. a judge that was still
    booting when the operator pressed it. Idempotent."""
    p = run_dir(run_id) / ".clear"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    return p


def clear_requested(run_id: str) -> bool:
    try:
        return (run_dir(run_id) / ".clear").is_file()
    except (OSError, ValueError):
        return False


def clear_stop_markers(run_id: str) -> bool:
    """Remove a ⏹ STOP's ``.stop`` / ``.clear`` markers — a RESUME is the operator's later word
    and supersedes the stop that ended the run (left in place, the resumed loop's
    ``abort_check`` would end it again on its first poll). True iff a marker was removed."""
    removed = False
    for name in (".stop", ".clear"):
        try:
            (run_dir(run_id) / name).unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed


# ------------------------------------------------- LANDING GATE: the SU's rails-released marker
def landed_marker_path(run_id: str) -> Path:
    """The ``.landed`` marker the SUPERVISOR writes when its LANDING checklist is complete.

    File-based for the SAME reason ``.stop`` is (:func:`stop_marker_path`): the writer is a bash
    ``bin/supervisor landed`` in the SU's own pane, and the reader is the obs-side pane-close
    sweep in another thread — an in-memory flag reaches neither.

    It means exactly ONE thing: *merge, push and the deploy-restart are DONE, so there is nothing
    left for the PANE AUTOCLOSE grace window to protect* — :func:`conveyor_engine.panes.sweep_shipped_panes`
    may close this run's panes NOW instead of waiting out ``autoclose_delay_minutes``. It does NOT
    itself open the DEPARTURE GATE: the rails open when the panes are actually CLOSED, never
    because a marker exists (:mod:`conveyor_engine.landing`). Signing off is therefore what makes
    the gap between trains the real landing time — by closing the panes early, not by skipping
    them."""
    return run_dir(run_id) / ".landed"


def mark_landed(run_id: str, when: Optional[str] = None) -> str:
    """Record that this run's landing is complete (idempotent — the FIRST stamp stands).

    The engine-side twin of ``bin/supervisor landed``; returns the stamp in force."""
    p = landed_marker_path(run_id)
    existing = landed_at(run_id)
    if existing:
        return existing
    stamp = when or _now_iso()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(stamp + "\n", encoding="utf-8")
    return stamp


def landed(run_id: str) -> bool:
    """True iff the SU has signed this run's landing off (the ``.landed`` marker exists)."""
    try:
        return landed_marker_path(run_id).is_file()
    except (OSError, ValueError):
        return False


def landed_at(run_id: str) -> str:
    """The ISO stamp inside the ``.landed`` marker, or ``""`` when absent/empty/unreadable."""
    try:
        return landed_marker_path(run_id).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return ""


def run_json_path(run_id: str) -> Path:
    return run_dir(run_id) / "run.json"


def _log_header(run_id: str) -> str:
    return (
        f"# train {run_id} log — append-only\n"
        "# entry shape: [<iso-ts>] <name> (<role>): <text>\n"
        "# verdicts (gate roles): DECISION: PASS|NEEDS_FIX|FAIL — <reason> · "
        "BLOCKER: <why> · QUESTION: <q>\n"
    )


# The role commands (``bin/<role>``) run ONE shared, stdlib-only Python dispatcher —
# ``common/role_cli.py``, frozen into each run's ``bin/lib/`` — which reads its context from
# flags baked by the per-role launchers, so it works from ANY fresh shell with no env. Appends
# take ``.train.lock`` through ``observatory.platform.make_file_lock`` and emit the exact
# ``[iso] name (role): text`` shape normalize._ENTRY_RE parses. (The retired bash dispatcher it
# replaced lives on only as a parity fixture: tests/fixtures/bash_role_dispatchers/.)


def _shq(s: str) -> str:
    """Strip shell-dangerous chars from a value baked into a wrapper (copied crew guard)."""
    return str(s).replace('"', "").replace("'", "").replace("$", "").replace("`", "")


def write_run_cli(run_id: str, *, coder2: bool = False) -> None:
    """Emit ``bin/train`` (the bare dispatcher) + ``bin/<role>`` launchers with the run dir baked in.

    Each launcher points the dispatcher at THIS run dir and its role token, so an agent can
    ``bin/coder log "…"`` / ``bin/auditor verdict PASS "…"`` from any fresh shell — a
    ``#!/bin/sh`` script on every OS, plus ``bin/<role>.cmd`` on Windows
    (:func:`common.role_cli.write_launcher`). The dispatcher itself is frozen into ``bin/lib/``.

    ``coder2`` (the card's loadout sets a second coder) also writes ``bin/coder2`` — and ONLY
    then: its existence is what ``bin/auditor switch-coder`` checks, so a run without CO2 has no
    trace of one."""
    d = run_dir(run_id)
    bindir = d / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    script = role_cli.install_lib(bindir)
    # OBS_ROOT: the observatory's own repo, which `landing-check` / `queue-restart` compare the
    # run's repo_root against (the only runs whose landing restarts the observatory).
    obs = ("--obs-root", _shq(str(_main_suite_root())))
    role_cli.write_launcher(bindir / "train", script=script, kind="train", flags=(obs,))
    for code in (*ROLE_KEYS, *(("CO2",) if coder2 else ())):
        tok = ROLE_TOKEN[code]
        role_cli.write_launcher(
            bindir / tok, script=script, kind="train",
            flags=(obs, ("--dir", str(d)), ("--role", tok), ("--name", _shq(ROLE_TITLE[code]))))


def write_run_json(run_id: str, *, card_slug: str, workspace: str,
                   roles: Optional[dict] = None, status: str = "departing",
                   panes: Optional[dict] = None, shipped_at: Optional[str] = None,
                   panes_closed: Optional[dict] = None,
                   panes_close_failed: Optional[dict] = None,
                   branch: Optional[str] = None, repo_root: Optional[str] = None,
                   merge_hash: Optional[str] = None,
                   reaped_at: Optional[str] = None,
                   lane: Optional[int] = None,
                   hold: Optional[dict] = None,
                   coder_switch: Optional[dict] = None,
                   setup_checkpoints: Optional[dict] = None,
                   pending_adjudication: Optional[dict] = None) -> Path:
    """Write ``run.json`` atomically AND durably (``common.atomic``: tmp + fsync + os.replace
    + parent-dir fsync). ``updated_at`` is refreshed each call.

    ``panes`` (T4b) is the role→pane-session-id map departure records for the autoclose
    ownership check; when omitted the existing value round-trips unchanged so callers that
    only touch ``status``/``roles`` (e.g. :func:`set_status`) never drop it. The DELAYED-CLOSE
    bookkeeping round-trips the same way:

    * ``shipped_at`` — ISO stamp of the moment the run reached ✅ SHIPPED. The delayed close
      is measured from HERE (never from ``updated_at``, which any later write would move).
    * ``panes_closed`` — ``{role: iso}`` for panes the sweep has already closed (so a second
      sweep tick never re-closes — or re-*fails* on — a pane that is already gone).
    * ``panes_close_failed`` — ``{role: {attempts, error, at}}`` for panes whose close call
      failed; the sweep retries them until ``attempts`` hits its cap, then leaves them alone.

    ``branch`` / ``repo_root`` (the BRANCH JANITOR, :mod:`conveyor_engine.branch_janitor`) are
    the git identity :func:`departure.depart_and_run` already resolved via ``workspace.prepare``
    — persisted here (``None`` round-trips the existing value, same convention as the panes
    dicts) so the deferred reap sweep can find THIS run's own worktree + branch long after the
    in-memory :class:`conveyor_engine.loop.RunContext` that departed it is gone. ``merge_hash``
    mirrors what SU reported (recorded on the CARD by :mod:`transitions`; kept here too so the
    reap sweep never has to guess from a card that may have moved on by the time it runs).
    ``reaped_at`` — ISO stamp once the janitor has torn this run's worktree/branch down, so a
    later sweep tick never re-reaps (or re-deletes-and-fails-loud on) an already-reaped run.
    ``lane`` — the Crew Train lane (1..3) this run rides; ``None`` round-trips the existing
    value, and a run.json written before lanes reads as lane 1.
    ``hold`` — the run's last operator HOLD (:func:`set_hold`): ``{question, to, grant, index,
    since, source}`` while it waits, plus ``ruling_index`` once an ``OPERATOR RULING`` resolved
    it. ``None`` round-trips the existing record; ``{}`` clears it.
    ``coder_switch`` — the run's switch to its SECOND CODER (:func:`set_coder_switch`):
    ``{index, by, reason, at}`` once the engine has acted on a ``CODER SWITCH`` entry. ``None``
    round-trips it; the key is written only once a run has switched, so a run without a
    switch keeps exactly today's run.json shape.
    ``setup_checkpoints`` — panes a NOT DELIVERED stopped mid-setup (:func:`set_setup_checkpoints`):
    ``None`` round-trips it; written only while one is pending (``{}`` removes the key).
    """
    p = run_json_path(run_id)
    existing = read_run(run_id) or {}

    def _dict(passed, key: str) -> dict:
        if isinstance(passed, dict):
            return passed
        cur = existing.get(key)
        return cur if isinstance(cur, dict) else {}

    def _str(passed: Optional[str], key: str) -> str:
        if passed is not None:
            return passed
        return str(existing.get(key) or "")

    try:
        lane_v = int(lane if lane is not None else (existing.get("lane") or 1))
    except (TypeError, ValueError):
        lane_v = 1
    data = {
        "run_id": run_id,
        "card_slug": card_slug,
        "workspace": workspace,
        "branch": _str(branch, "branch"),
        "repo_root": _str(repo_root, "repo_root"),
        "roles": roles if isinstance(roles, dict) else {},
        "panes": _dict(panes, "panes"),
        "status": status,
        "shipped_at": shipped_at if shipped_at else (existing.get("shipped_at") or ""),
        "panes_closed": _dict(panes_closed, "panes_closed"),
        "panes_close_failed": _dict(panes_close_failed, "panes_close_failed"),
        "merge_hash": _str(merge_hash, "merge_hash"),
        "reaped_at": reaped_at if reaped_at else (existing.get("reaped_at") or ""),
        "lane": lane_v if 1 <= lane_v <= 3 else 1,
        "hold": _dict(hold, "hold"),
        "created_at": existing.get("created_at") or _now_iso(),
        "updated_at": _now_iso(),
    }
    switch = _dict(coder_switch, "coder_switch")
    if switch:
        data["coder_switch"] = switch
    checkpoints = _dict(setup_checkpoints, "setup_checkpoints")
    if checkpoints:
        data["setup_checkpoints"] = checkpoints
    pending = _dict(pending_adjudication, "pending_adjudication")
    if pending:
        data["pending_adjudication"] = pending
    # DURABLE, not merely atomic (B4): the previous tempfile + ``os.replace`` pair left the
    # bytes (and the rename) unflushed, so a machine-level crash could resurrect a run manifest
    # that is EMPTY or a stale generation — the run's status/panes bookkeeping is exactly what a
    # crash-recovery sweep reads back. ``common.atomic`` is the repo's one primitive (fsync of
    # the file AND of the parent dir, the shape 8 other writer sites already use). The keyword
    # knobs below reproduce the previous on-disk bytes EXACTLY: insertion-ordered keys (no
    # ``sort_keys``), ``indent=2``, ``ensure_ascii=False``, one trailing newline.
    atomic_write_json(p, data, ensure_ascii=False, indent=2,
                      sort_keys=False, trailing_newline=True)
    return p


def read_run(run_id: str) -> Optional[dict]:
    try:
        return json.loads(run_json_path(run_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def set_status(run_id: str, status: str) -> Optional[Path]:
    """Update just the ``status`` on an existing run.json (round-trips the rest)."""
    data = read_run(run_id)
    if data is None:
        return None
    return write_run_json(run_id, card_slug=data.get("card_slug", ""),
                          workspace=data.get("workspace", ""),
                          roles=data.get("roles") or {}, status=status,
                          panes=data.get("panes") or {})


def set_panes(run_id: str, panes: dict) -> Optional[Path]:
    """Merge role→pane-session-id ids onto ``run.json`` (T4b: the autoclose ownership record).

    Missing/empty ids are dropped so a partial departure (a failed spawn) still records the
    roles that DID spawn; ``None`` (no existing run.json) never crashes — just returns None."""
    data = read_run(run_id)
    if data is None:
        return None
    existing = data.get("panes") if isinstance(data.get("panes"), dict) else {}
    merged = {**existing, **{k: v for k, v in (panes or {}).items() if v}}
    return write_run_json(run_id, card_slug=data.get("card_slug", ""),
                          workspace=data.get("workspace", ""),
                          roles=data.get("roles") or {}, status=data.get("status", "departing"),
                          panes=merged)


def get_panes(run_id: str) -> dict:
    """The recorded role→pane-session-id map, ``{}`` if absent (old run.json degrades clean)."""
    data = read_run(run_id) or {}
    panes = data.get("panes")
    return panes if isinstance(panes, dict) else {}


# ----------------------------------------------- the DELAYED pane close (shipped_at + marks)
def _rewrite(data: dict, **fields) -> Path:
    """Re-write an existing run.json with ``fields`` overridden (everything else round-trips)."""
    base = {
        "card_slug": data.get("card_slug", ""),
        "workspace": data.get("workspace", ""),
        "branch": data.get("branch") or "",
        "repo_root": data.get("repo_root") or "",
        "roles": data.get("roles") or {},
        "status": data.get("status", "departing"),
        "panes": data.get("panes") or {},
        "shipped_at": data.get("shipped_at") or "",
        "panes_closed": data.get("panes_closed") or {},
        "panes_close_failed": data.get("panes_close_failed") or {},
        "merge_hash": data.get("merge_hash") or "",
        "reaped_at": data.get("reaped_at") or "",
        "hold": data.get("hold") if isinstance(data.get("hold"), dict) else {},
        "coder_switch": (data.get("coder_switch") if isinstance(data.get("coder_switch"), dict)
                         else {}),
        "setup_checkpoints": (data.get("setup_checkpoints")
                              if isinstance(data.get("setup_checkpoints"), dict) else {}),
        "pending_adjudication": (data.get("pending_adjudication")
                                 if isinstance(data.get("pending_adjudication"), dict) else {}),
    }
    base.update(fields)
    return write_run_json(data.get("run_id", ""), **base)


def set_shipped_at(run_id: str, when: Optional[str] = None) -> str:
    """Stamp the ISO moment this run reached ✅ SHIPPED — the clock the delayed close runs on.

    IDEMPOTENT and never re-stamped: if a stamp is already recorded it is returned unchanged,
    so a re-write of run.json (or a second ship path) can't push the close deadline forward.
    Returns the stamp in force, or ``""`` when there is no run.json to stamp."""
    data = read_run(run_id)
    if data is None:
        return ""
    existing = data.get("shipped_at") or ""
    if existing:
        return str(existing)
    stamp = when or _now_iso()
    _rewrite(data, shipped_at=stamp)
    return stamp


def get_shipped_at(run_id: str) -> str:
    """The recorded ✅ SHIPPED ISO stamp, ``""`` when absent (a pre-delay run.json)."""
    return str((read_run(run_id) or {}).get("shipped_at") or "")


def set_merge_hash(run_id: str, merge_hash: str) -> None:
    """Record SU's reported merge/push hash on run.json (the BRANCH JANITOR's own copy — the
    card carries this too, but a card can move on to a later run before the reap sweep gets
    to this one; the manifest is the durable, run-scoped truth)."""
    data = read_run(run_id)
    if data is None:
        return
    _rewrite(data, merge_hash=str(merge_hash or ""))


def get_merge_hash(run_id: str) -> str:
    """The recorded merge/push hash, ``""`` for a branch-ready ship (or a pre-B5 run.json)."""
    return str((read_run(run_id) or {}).get("merge_hash") or "")


def mark_reaped(run_id: str, when: Optional[str] = None) -> str:
    """Stamp the ISO moment the BRANCH JANITOR reaped this run's worktree/branch — IDEMPOTENT,
    same shape as :func:`set_shipped_at`, so a later sweep tick can never re-reap (and
    re-delete-and-fail-loud on) an already-torn-down run."""
    data = read_run(run_id)
    if data is None:
        return ""
    existing = data.get("reaped_at") or ""
    if existing:
        return str(existing)
    stamp = when or _now_iso()
    _rewrite(data, reaped_at=stamp)
    return stamp


def is_reaped(run_id: str) -> bool:
    """True iff this run's worktree/branch have already been reaped."""
    return bool((read_run(run_id) or {}).get("reaped_at"))


def parse_iso(stamp: str) -> Optional[float]:
    """ISO stamp → epoch seconds; ``None`` on anything unparseable (a naive stamp is read as
    local time, matching :func:`_now_iso`'s writer). A run whose stamp we cannot read is
    NEVER closed on a guess — the sweep skips it."""
    try:
        dt = _dt.datetime.fromisoformat(str(stamp or "").strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.timestamp()


def mark_pane_closed(run_id: str, role: str, when: Optional[str] = None) -> None:
    """Record that ``role``'s pane is CLOSED — the sweep never touches it again."""
    data = read_run(run_id)
    if data is None:
        return
    closed = dict(data.get("panes_closed") or {})
    closed[role] = when or _now_iso()
    failed = dict(data.get("panes_close_failed") or {})
    failed.pop(role, None)                       # a late success clears the failure record
    _rewrite(data, panes_closed=closed, panes_close_failed=failed)


def mark_orphaned(run_id: str) -> bool:
    """Finalize a run ABANDONED mid-flight (its driver died) to the terminal ``orphaned`` status.

    An obs restart/kill drops the driver of any ``departing``/``running`` run, freezing its
    run.json ACTIVE forever — and :func:`conveyor_engine.landing.landing_hold` reads an ACTIVE
    run's still-open panes as an infinite, ceiling-less hold, so the rails never reopen (the
    2026-07-21 stuck board). Stamping ``orphaned`` sends landing_hold down its "an ended run
    lands nothing" branch, freeing the rails WITHOUT closing the panes — they stay readable, and
    the autoclose sweep (shipped-only) leaves them for the operator or the ⟳ button to close.

    Terminal-safe + idempotent: ONLY a still-ACTIVE run is touched; a ``shipped``/``blocked``/
    already-``orphaned`` run is left exactly as it is. Returns ``True`` iff it flipped one. The
    caller is responsible for the "no LIVE driver holds this run" check — a genuinely-driven run
    (its pid alive in the run lock) must never be orphaned out from under its own engine."""
    data = read_run(run_id)
    if data is None:
        return False
    if str(data.get("status") or "") not in ("departing", "running"):
        return False
    _rewrite(data, status="orphaned")
    return True


#: The run.json status of a run HELD for the operator (a ``blocker-hold`` ruling, or an
#: operator-addressed ``QUESTION:``): its driver is alive and polling, its panes are alive, its
#: card is ⛔ "WAITING FOR OPERATOR", and an ``OPERATOR RULING`` entry resumes it.
HELD = "held"


def set_hold(run_id: str, hold: dict, *, status: Optional[str] = None) -> None:
    """Record the run's operator HOLD (``{}`` clears it), optionally moving ``status`` in the same
    write — so a reader never sees ``held`` without the question it is held on."""
    data = read_run(run_id)
    if data is None:
        return
    fields: dict = {"hold": dict(hold or {})}
    if status is not None:
        fields["status"] = status
    _rewrite(data, **fields)


def set_coder_switch(run_id: str, record: dict) -> None:
    """Record the run's switch to its SECOND CODER: ``{index, by, reason, at}`` (the
    ``CODER SWITCH`` log entry's index, who filed it, why, and when the engine acted on it)."""
    data = read_run(run_id)
    if data is None:
        return
    _rewrite(data, coder_switch=dict(record or {}))


def set_setup_checkpoints(run_id: str, checkpoints: dict) -> None:
    """Record the SETUP CHECKPOINTS of panes a NOT DELIVERED stopped mid-setup (card 2026-11-28):
    ``{seat: {"pane": <session id>, "after": <index of the last setup step resolved>}}`` — so a
    ruling, and a ``trainctl resume`` after the driver died, goes on with that pane's setup from
    the next step and briefs it, never retyping a step and never taking it for briefed. ``{}``
    clears it."""
    data = read_run(run_id)
    if data is None:
        return
    _rewrite(data, setup_checkpoints={str(k): dict(v) for k, v in (checkpoints or {}).items()})


def set_pending_adjudication(run_id: str, record: dict) -> None:
    """Record the SU adjudication of a blocker that is still PENDING (card 2026-11-28):
    ``{"blocker": {"index", "text"}, "prompted": bool, "nudged": bool}`` — its prompt was typed,
    its follow-up nudge was typed. A ruling, and a ``trainctl resume`` (a new driver), go back to
    THAT adjudication — waiting for the judge, never retyping what was typed. ``{}`` clears it."""
    data = read_run(run_id)
    if data is None:
        return
    _rewrite(data, pending_adjudication=dict(record or {}))


def get_pending_adjudication(run_id: str) -> dict:
    """The run's pending SU adjudication (``{}`` when none)."""
    rec = (read_run(run_id) or {}).get("pending_adjudication")
    return rec if isinstance(rec, dict) else {}


def get_setup_checkpoints(run_id: str) -> dict:
    """The run's recorded setup checkpoints (``{}`` when none)."""
    rec = (read_run(run_id) or {}).get("setup_checkpoints")
    return rec if isinstance(rec, dict) else {}


def get_coder_switch(run_id: str) -> dict:
    """The run's recorded coder switch, ``{}`` when it never switched."""
    rec = (read_run(run_id) or {}).get("coder_switch")
    return rec if isinstance(rec, dict) else {}


def get_hold(run_id: str) -> dict:
    """The run's last operator HOLD record, ``{}`` when it never held (or a pre-HOLD run.json)."""
    hold = (read_run(run_id) or {}).get("hold")
    return hold if isinstance(hold, dict) else {}


def is_held(run_id: str) -> bool:
    """True iff the run is HELD for the operator right now (run.json status ``held``)."""
    return str((read_run(run_id) or {}).get("status") or "") == HELD


def end_dead_hold(run_id: str) -> bool:
    """A HELD run whose driver died (an observatory restart/kill) ends ``blocked`` — RESUMABLE.

    Held is a LIVE state: the loop that polls for the operator's ruling lives in the driver. With
    the driver gone nothing will ever read the ruling, so the run is ended exactly like any other
    terminal block — and ``trainctl resume`` picks it up, ruling and all. Only a ``held`` run is
    touched; the caller checks that no live run lock still drives it. True iff it flipped one."""
    data = read_run(run_id)
    if data is None or str(data.get("status") or "") != HELD:
        return False
    _rewrite(data, status="blocked")
    return True


def reopen_pane(run_id: str, role: str) -> None:
    """Forget a CLOSED/failed-close mark for ``role`` — its seat was re-spawned (a RESUME), so the
    new pane is open and the landing gate / autoclose sweep must see it. No-op when unmarked."""
    data = read_run(run_id)
    if data is None:
        return
    closed = dict(data.get("panes_closed") or {})
    failed = dict(data.get("panes_close_failed") or {})
    if role not in closed and role not in failed:
        return
    closed.pop(role, None)
    failed.pop(role, None)
    _rewrite(data, panes_closed=closed, panes_close_failed=failed)


def mark_pane_close_failed(run_id: str, role: str, error: str) -> int:
    """Record a FAILED close attempt for ``role``; returns the new attempt count.

    Persisted (not in-memory) on purpose: the retry budget must survive an observatory restart,
    or a pane the sweep can never close would be retried forever — a log line every tick."""
    data = read_run(run_id)
    if data is None:
        return 0
    failed = dict(data.get("panes_close_failed") or {})
    prev = failed.get(role) if isinstance(failed.get(role), dict) else {}
    attempts = int(prev.get("attempts", 0) or 0) + 1
    failed[role] = {"attempts": attempts, "error": str(error or ""), "at": _now_iso()}
    _rewrite(data, panes_close_failed=failed)
    return attempts


def list_run_ids() -> list:
    """Every run id under the runs root, oldest first (``[]`` when the root does not exist)."""
    try:
        return sorted(p.name for p in _runs_root().iterdir()
                      if p.is_dir() and _RUN_ID_RE.match(p.name))
    except OSError:
        return []


def append_log(run_id: str, name: str, role_token: str, text: str) -> None:
    """Append one engine/system audit line in the exact entry shape (Python side).

    Agents log via the emitted ``bin/<role>`` wrappers; the engine itself uses this."""
    line = f"[{_now_iso()}] {name} ({role_token}): {text}\n"
    with open(log_path(run_id), "a", encoding="utf-8") as fh:
        fh.write(line)


def append_operator_ruling(run_id: str, text: str) -> str:
    """Append ONE ``OPERATOR RULING`` entry from the ``operator`` role — exactly the line
    ``bin/train --role operator --name Operator log "OPERATOR RULING …"`` writes, under the SAME
    ``.train.lock`` lock the bin scripts append with (an agent may be logging this instant).
    ``text`` without the token gets it prefixed. Returns the entry text written."""
    body = " ".join((text or "").split())
    if not body.startswith("OPERATOR RULING"):
        body = f"OPERATOR RULING: {body}"
    return append_operator_entry(run_id, body)


def append_operator_entry(run_id: str, text: str) -> str:
    """Append ONE entry from the ``operator`` role (``Operator (operator): <text>``) under the
    run's ``.train.lock`` lock (``make_file_lock``) — the shared writer behind an ``OPERATOR RULING`` and the
    operator's ``CODER SWITCH``. Returns the entry text written."""
    body = " ".join((text or "").split())
    line = f"[{_now_iso()}] Operator (operator): {body}\n"
    d = run_dir(run_id)
    with open(d / ".train.lock", "a", encoding="utf-8") as lk:
        with make_file_lock().hold(lk):
            with open(log_path(run_id), "a", encoding="utf-8") as fh:
                fh.write(line)
    return body


def run_lane(data) -> int:
    """The lane a run.json rides (1 when missing/garbage — every run before lanes)."""
    try:
        n = int((data or {}).get("lane") or 1)
    except (TypeError, ValueError, AttributeError):
        return 1
    return n if 1 <= n <= 3 else 1


def prepare_run(run_id: str, *, card_slug: str, workspace: str,
                roles: Optional[dict] = None, status: str = "departing",
                branch: str = "", repo_root: str = "", lane: int = 1) -> Path:
    """Create the run dir tree + all artifacts (log.md header, run.json, bin scripts).

    ``branch``/``repo_root`` (the BRANCH JANITOR's identity, optional) are the git worktree
    :func:`departure.depart_and_run` already resolved via ``workspace.prepare`` — recorded so
    the deferred reap sweep can find this run's own worktree/branch without a live
    :class:`conveyor_engine.loop.RunContext`.

    Idempotent: the log header is only written for a new/empty log. Returns the run dir."""
    d = run_dir(run_id)
    d.mkdir(parents=True, exist_ok=True)
    lp = log_path(run_id)
    if not lp.exists() or lp.stat().st_size == 0:
        lp.write_text(_log_header(run_id), encoding="utf-8")
    write_run_json(run_id, card_slug=card_slug, workspace=workspace, roles=roles, status=status,
                   branch=branch, repo_root=repo_root, lane=lane)
    write_run_cli(run_id, coder2=bool((roles or {}).get("CO2")))
    init_coder_notes(run_id)
    return d


# --- per-run coder scratch memory --------------------------------------------
# The WORKER HANDOFF GATE gives log.md a single job for the CO: the final `DONE:` handoff. That
# leaves the coder with nowhere to keep running notes across a long turn — so the engine
# provisions one, per run. SCRATCH MEMORY ONLY: never a deliverable, never committed, never read
# by a gate, and DELETED when the run is reaped (see `clear_coder_notes`). The train has exactly
# one coder STEP, so unlike the crew there is only ever one file — a second coder (CO2) that
# takes the run over after a coder switch SHARES it and keeps what coder 1 wrote.
#: The train coder's per-run scratch pad, in the RUN dir (which outlives the worktree).
CODER_NOTES_NAME = "coder_notes.md"


def coder_notes_path(run_id: str) -> Path:
    """Absolute path of this run's coder scratch-memory file."""
    return run_dir(run_id) / CODER_NOTES_NAME


def init_coder_notes(run_id: str) -> None:
    """Create the EMPTY notes file (idempotent — existing notes are never overwritten).

    Provisioned EMPTY so the coder can tell "the engine made me a scratchpad" from "someone left
    a file here", and so an idempotent `prepare_run` re-run cannot eat live notes."""
    p = coder_notes_path(run_id)
    try:
        if not p.exists():
            p.write_text("", encoding="utf-8")
    except OSError:  # scratch provisioning must never block a departure
        pass


def clear_coder_notes(run_id: str) -> bool:
    """Delete this run's coder notes. True iff a file was removed.

    Called when the run is reaped. Scratch does not outlive its run: it is per-run context, and a
    stale file would silently become the next reader's "memory" of a finished run."""
    p = coder_notes_path(run_id)
    try:
        if p.exists():
            p.unlink()
            return True
    except OSError:  # a locked/vanished scratch file must never break the reap
        pass
    return False
