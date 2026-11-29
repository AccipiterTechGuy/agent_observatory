"""restart_queue.py — the QUEUED observatory restart (Crew Train lanes, invariants R1/R2).

With one lane, a supervisor that lands a run restarts the observatory itself (its LANDING
checklist's deploy-verify step), guarded by ``bin/supervisor landing-check``. With 2–3 lanes
another lane can be mid-run at that moment — and the conveyor engine of EVERY lane lives inside
the observatory process, so a restart then would kill those runs (R1). So instead of skipping
the restart, the supervisor QUEUES it (``bin/supervisor queue-restart``), and the autofeed's
housekeeping tick performs it the moment no lane is departing or running:

* ``train_runs/.restart_pending.json`` — ``{run_id, requested_at, requested_ts}`` — the queue
  (one slot: a second request while one is pending is the same restart). While it exists, no
  lane departs (R2: a train departed now would only be killed by the restart it is waiting on).
* :func:`service` — called every housekeeping tick. Fires the restart when no lane holds a live
  run lock, logging it in the REQUESTING run's ``log.md``; the new process finds the request
  older than its own boot and clears it ("restart done"). A fire that never killed us (the
  restart command failed) is given up after :data:`FIRE_GRACE_S` so the board can never freeze
  behind a restart that will not happen.
* ``train_runs/.observatory_boot.json`` — ``{pid, booted_at, booted_ts}`` — written when the
  autofeed loop starts, so a reader in ANOTHER process (``python -m conveyor_engine --live``)
  can tell when the observatory last restarted (R2/R3 in :mod:`conveyor_engine.landing`).

Every file sits under the ``train_runs/`` root (``OBSERVATORY_TRAIN_RUNS_DIR``), so a test that
isolates the runs dir isolates these too.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

from common.atomic import atomic_write_json

from . import runs

PENDING_NAME = ".restart_pending.json"
BOOT_NAME = ".observatory_boot.json"
#: How long a fired restart may take before this (still alive) process gives up on it.
FIRE_GRACE_S = 180.0

_NoopAudit: Callable[[str], None] = lambda text: None  # noqa: E731


def pending_path() -> Path:
    return runs._runs_root() / PENDING_NAME


def boot_path() -> Path:
    return runs._runs_root() / BOOT_NAME


def _read_json(p: Path) -> Optional[dict]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(p: Path, data: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(p, data, ensure_ascii=False, indent=2, sort_keys=False, trailing_newline=True)


# ------------------------------------------------------------------ process boot time
def _own_boot_ts() -> float:
    """When THIS process started (psutil), or the module import time as a fallback."""
    try:
        import psutil
        return float(psutil.Process(os.getpid()).create_time())
    except Exception:  # noqa: BLE001
        return _IMPORT_TS


_IMPORT_TS = time.time()


def stamp_boot() -> dict:
    """Record that the observatory (this process) booted — called once by the autofeed loop."""
    data = {"pid": os.getpid(), "booted_at": runs._now_iso(), "booted_ts": _own_boot_ts()}
    try:
        _write_json(boot_path(), data)
    except Exception:  # noqa: BLE001 — a convenience stamp, never load-bearing
        pass
    return data


def observatory_boot_ts() -> float:
    """When the running observatory booted.

    Read from the boot stamp while its pid is alive (correct from any process); otherwise this
    process's own start — which IS the observatory's when the caller lives inside it."""
    data = _read_json(boot_path()) or {}
    try:
        pid = int(data.get("pid") or 0)
        ts = float(data.get("booted_ts") or 0.0)
    except (TypeError, ValueError):
        pid, ts = 0, 0.0
    if pid and ts:
        try:
            from observatory.platform import pid_alive
            if pid_alive(pid):
                return ts
        except Exception:  # noqa: BLE001
            pass
    return _own_boot_ts()


# ------------------------------------------------------------------ the queue
def read_pending() -> Optional[dict]:
    """The queued restart, or ``None``."""
    data = _read_json(pending_path())
    if not data or not data.get("run_id"):
        return None
    return data


def is_pending() -> bool:
    return read_pending() is not None


def request(run_id: str) -> dict:
    """Queue an observatory restart on behalf of ``run_id``. Idempotent: a restart already
    queued stands (one restart serves every request). Returns the request in force."""
    existing = read_pending()
    if existing:
        return existing
    data = {"run_id": str(run_id), "requested_at": runs._now_iso(), "requested_ts": time.time()}
    _write_json(pending_path(), data)
    return data


def clear() -> None:
    try:
        pending_path().unlink()
    except OSError:
        pass


def _log(run_id: str, text: str) -> None:
    try:
        runs.append_log(run_id, "conveyor", "system", text)
    except Exception:  # noqa: BLE001 — a log line is never worth a failed tick
        pass


def _restart_command() -> list:
    """The observatory's own restart path (``restart_observatory.sh`` → ``suitectl restart``)."""
    script = Path(__file__).resolve().parent.parent / "restart_observatory.sh"
    return ["sh", str(script)]


def launch_restart() -> None:
    """Start the restart DETACHED (own session), so stopping this process does not stop it."""
    out = runs._runs_root() / ".restart_observatory.log"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "ab") as fh:
        subprocess.Popen(_restart_command(), stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True,
                         cwd=str(Path(__file__).resolve().parent.parent))


def service(audit: Optional[Callable[[str], None]] = None, *,
            launcher: Optional[Callable[[], None]] = None,
            now: Optional[float] = None) -> str:
    """One housekeeping step for the queue — see :func:`_service`. Runs under the BOARD lock
    (``train_store.store_lock()``, held across threads and processes): the departure commitment
    (:func:`departure.claim_card`) takes the same lock, so "no lane is running → fire" can never
    interleave with a lane — the autofeed's or a ``--live`` driver's — claiming a card (R1/R2)."""
    import train_store
    with train_store.store_lock():
        return _service(audit, launcher=launcher, now=now)


def _service(audit: Optional[Callable[[str], None]] = None, *,
             launcher: Optional[Callable[[], None]] = None,
             now: Optional[float] = None) -> str:
    """One housekeeping step for the queue. Returns what happened:

    ``""`` nothing queued · ``"done"`` the requested restart already happened (cleared) ·
    ``"waiting"`` a lane is still departing/running (R1) · ``"fired"`` restart launched now ·
    ``"firing"`` launched earlier, still going down · ``"failed"`` launched but never happened
    (cleared, logged) · ``"error"`` the launch itself raised (cleared, logged) ·
    ``"refused"`` the requesting run's repo is not the observatory's (cleared, logged)."""
    say = audit or _NoopAudit
    pend = read_pending()
    if pend is None:
        return ""
    when = time.time() if now is None else now
    run_id = str(pend.get("run_id") or "")
    # Only a card whose repo IS the observatory's may restart it (2026-10-02: a worm-game SU
    # queued one through a run dir whose bin/ predated queue-restart's own refusal). A run with
    # no readable repo_root keeps the old behaviour.
    repo = str((runs.read_run(run_id) or {}).get("repo_root") or "") if run_id else ""
    if repo:
        from . import landing
        if not landing.is_observatory_repo(repo):
            clear()
            _log(run_id, f"observatory restart REFUSED — this run's repo ({repo}) is not the "
                         f"observatory's; only an observatory-repo card's landing restarts it. "
                         f"The queue is cleared; nothing restarts.")
            say(f"autofeed: refused the observatory restart queued by run {run_id} (not an "
                f"observatory-repo run)")
            return "refused"
    try:
        req_ts = float(pend.get("requested_ts") or 0.0)
    except (TypeError, ValueError):
        req_ts = 0.0
    boot = _own_boot_ts()
    if req_ts and boot > req_ts and int(pend.get("fired_pid") or 0) != os.getpid():
        clear()
        _log(run_id, f"observatory restart DONE — the observatory booted at "
                     f"{time.strftime('%H:%M:%S', time.localtime(boot))}, after this run "
                     f"queued it; the rails are open again.")
        say(f"autofeed: queued observatory restart for run {run_id} is done — rails open")
        return "done"
    fired_ts = pend.get("fired_ts")
    if fired_ts:
        try:
            age = when - float(fired_ts)
        except (TypeError, ValueError):
            age = FIRE_GRACE_S + 1
        if age > FIRE_GRACE_S:
            clear()
            _log(run_id, f"observatory restart FAILED — launched {int(age)}s ago but this "
                         f"process is still running; the queue is cleared so the rails reopen. "
                         f"Restart it by hand (see train_runs/.restart_observatory.log).")
            say(f"autofeed: queued observatory restart for run {run_id} never happened — cleared")
            return "failed"
        return "firing"
    from . import runlock
    live = runlock.live_locks()
    if live:
        if not pend.get("waiting_logged"):
            lanes = ", ".join(f"lane {lane} (run {lk.get('run_id')})" for lane, lk in sorted(live.items()))
            _log(run_id, f"observatory restart QUEUED — waiting for {lanes} to finish; no new "
                         f"train departs until the restart is done.")
            say(f"autofeed: observatory restart queued by run {run_id} waits for {lanes}")
            try:
                _write_json(pending_path(), {**pend, "waiting_logged": True})
            except Exception:  # noqa: BLE001
                pass
        return "waiting"
    try:
        _write_json(pending_path(), {**pend, "fired_pid": os.getpid(), "fired_ts": when,
                                     "fired_at": runs._now_iso()})
    except Exception:  # noqa: BLE001
        pass
    _log(run_id, "observatory restart RUNNING NOW — no lane is departing or running; the "
                 "queued restart this run asked for is being performed by the engine.")
    say(f"autofeed: performing the observatory restart queued by run {run_id}")
    try:
        (launcher or launch_restart)()
    except Exception as exc:  # noqa: BLE001
        clear()
        _log(run_id, f"observatory restart FAILED to launch: {exc} — restart it by hand.")
        say(f"autofeed: queued observatory restart for run {run_id} failed to launch: {exc}")
        return "error"
    return "fired"
