"""suite_control.selfupdate — the `suitectl update` orchestration (train card: self-update).

Ties :mod:`suite_control.gitpull` (safe pull) to the EXISTING transactional installer
(:mod:`suite_control.install`) and :class:`~suite_control.manager.SuiteManager` (restart) —
this module adds no new mutation machinery of its own, only the sequencing:

    idle gate -> fetch -> preflight -> fast-forward -> deps resync -> asset refresh -> restart

The deps step rebuilds only the tiers whose environments no longer match the checkout
(``Installer.resync_plan``), or exactly the tiers the operator named, and stops the services
on those environments first — the installer refuses to replace a live env. A code-only pull
rebuilds nothing and goes straight to the restart.

The whole sequence is naturally re-run-able: a kill between any two steps leaves git in a
consistent state (``merge --ff-only`` is one atomic ref update) and the installer heals its
OWN interrupted transaction via ``recover_interrupted()`` (called first thing inside
``Installer.install()``/``update()``) — so the next ``suitectl update`` invocation simply
starts over from the top and each step is a no-op once already satisfied.

Every step is appended to a progress file (:func:`read_progress`) so a caller driving this
from a detached process (see :func:`spawn_detached_update`) can be polled for live status
by ``GET /api/update/status`` while the actual work happens out-of-process.
"""
from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Optional

from . import gitpull
from .config import SuiteConfig

_PROGRESS_NAME = "update_progress.json"


def _log_dir(root: Path) -> Path:
    path = root / ".suite_install_logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _progress_path(root: Path) -> Path:
    return _log_dir(root) / _PROGRESS_NAME


def _helper_alive(pid: int) -> bool:
    """POSIX only (the helper is started with os.fork): is the update helper still running?
    A zombie (exited, not yet reaped by the server that forked it) counts as gone."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        return state != "Z"
    except (OSError, IndexError):
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_progress(root: Path) -> Optional[dict]:
    """The last-known update-run progress, or ``None`` if none has ever run.

    A "running" record still carrying the spawn-time ``pid`` (no step recorded yet) whose helper
    has died is reported as a failed start — so a helper that never got going cannot leave the
    UI stuck on "Updating…"."""
    try:
        data = json.loads(_progress_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    pid = data.get("pid") if isinstance(data, dict) else None
    if (isinstance(data, dict) and data.get("running") and isinstance(pid, int)
            and os.name == "posix" and not _helper_alive(pid)):
        data = dict(data, running=False, ok=False, finished_at=data.get("started_at"),
                    reason="the update helper exited before it started")
    return data


def _write_progress(root: Path, payload: dict) -> None:
    path = _progress_path(root)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


# --------------------------------------------------------------------------- #
# idle gate — the train's landing-gate discipline, extended to crew runs      #
# --------------------------------------------------------------------------- #
def idle_gate(root: Path) -> Optional[str]:
    """A short refusal reason iff a live crew or train run would be killed by a restart.

    Reuses the SAME train run lock (``conveyor_engine.runlock``) the train's own landing
    gate checks, plus a scan of on-disk crew state for a non-terminal crew. Both modules
    live under ``agent_observatory/`` with bare top-level imports (``from conveyor_engine
    import ...``), so — exactly like ``agent_observatory/app.py`` does at import time —
    that directory is put on ``sys.path`` first. Import failures mean "nothing to guard
    against" (an install with a broken/absent observatory package has no live runs to
    protect), not a refusal.
    """
    obs_dir = root / "agent_observatory"
    if str(obs_dir) not in sys.path:
        sys.path.insert(0, str(obs_dir))
    try:
        from conveyor_engine import runlock
    except Exception:
        runlock = None
    if runlock is not None:
        try:
            lock = runlock.peek()
        except Exception:
            lock = None
        if lock is not None:
            return (f"a train run is active (run_id={lock.get('run_id')}) — update refused "
                     f"while the run lock is held; a restart would kill it mid-run")
    try:
        from crew import manifest as crew_manifest
        from crew.models import BLOCKED, FORMING, RUNNING
    except Exception:
        return None
    active = {FORMING, RUNNING, BLOCKED}
    try:
        crew_ids = crew_manifest.list_crews()
    except Exception:
        return None
    for crew_id in crew_ids:
        try:
            state = crew_manifest.read_crew_md(crew_id)
        except Exception:
            continue
        status = getattr(state, "status", None) if state is not None else None
        if status in active:
            return (f"crew {crew_id} is active ({status}) — update refused while a crew "
                     f"is running; a restart would kill its engine loop")
    return None


def inside_ptyd_pane() -> bool:
    """True iff this process runs in an observatory terminal pane, on ptyd's terminal.

    ptyd puts ``PYTY_SESSION_ID`` in every pane's environment, and a pane's processes have the
    pane's PTY as their controlling terminal. ``suitectl update`` must not run there: its
    restart stops ptyd, which closes this pane and kills the update before it starts the suite
    again. Both signs are required — a service started from a pane inherits the variable but
    runs detached (no controlling terminal), and so does the dashboard's detached updater
    (:func:`spawn_detached_update` calls ``setsid``), which therefore is never refused.
    """
    if not os.environ.get("PYTY_SESSION_ID"):
        return False
    try:
        fd = os.open("/dev/tty", os.O_RDONLY | getattr(os, "O_NOCTTY", 0))
    except OSError:
        return False                  # no controlling terminal (or no /dev/tty on this OS)
    os.close(fd)
    return True


@dataclass
class UpdateResult:
    ok: bool
    refused: bool
    reason: Optional[str]
    steps: list = field(default_factory=list)


def run_update(config: SuiteConfig, *, manager=None, tiers: Iterable[str] | None = None,
                offline: bool = False, strict: bool = False,
                desktop_dir: Path | None = None, output: Callable[[str], None] = print) -> UpdateResult:
    """Run the full safe-update pipeline once, synchronously, in THIS process.

    Called either directly by ``suitectl.py update`` (a fresh process — safe to restart
    the service from) or as the body of the detached helper :func:`spawn_detached_update`
    launches on behalf of ``POST /api/update/run``. Never called in-process by the running
    web server itself — its own restart step would otherwise kill the request handling it.
    """
    root = config.root
    steps: list[dict] = []

    def record(step: str, ok: bool, message: str) -> None:
        entry = {"step": step, "ok": ok, "message": message, "at": time.time()}
        steps.append(entry)
        output(f"[update:{step}] {'ok' if ok else 'FAILED'} — {message}")
        _write_progress(root, {
            "started_at": steps[0]["at"], "finished_at": None, "running": True,
            "ok": None, "refused": False, "reason": None, "steps": list(steps),
        })

    def finish(ok: bool, *, refused: bool = False, reason: Optional[str] = None) -> UpdateResult:
        _write_progress(root, {
            "started_at": steps[0]["at"] if steps else time.time(),
            "finished_at": time.time(), "running": False,
            "ok": ok, "refused": refused, "reason": reason, "steps": list(steps),
        })
        return UpdateResult(ok=ok, refused=refused, reason=reason, steps=steps)

    record("gate", True, "checking for an active crew or train run")
    blocker = idle_gate(root)
    if blocker:
        steps[-1] = {"step": "gate", "ok": False, "message": blocker, "at": steps[-1]["at"]}
        output(f"[update:gate] REFUSED — {blocker}")
        return finish(False, refused=True, reason=blocker)

    status = gitpull.cached_status(root, force=True)
    record("fetch", status.fetch_ok, status.fetch_error or "fetched origin")
    if not status.fetch_ok:
        return finish(False, refused=True, reason=f"could not reach origin: {status.fetch_error}")

    pre = gitpull.preflight(status)
    record("preflight", pre.ok, "; ".join(pre.reasons) if pre.reasons else "working tree clean, no divergence")
    if not pre.ok:
        return finish(False, refused=True, reason="; ".join(pre.reasons))

    if status.commits_behind == 0:
        record("ff", True, "already up to date — nothing to fast-forward")
    else:
        ok, message = gitpull.fast_forward(root, status.branch)
        record("ff", ok, message or ("fast-forwarded" if ok else "fast-forward failed"))
        if not ok:
            return finish(False, refused=True, reason=f"fast-forward failed: {message}")

    from .install import TIER_ORDER, Installer
    if manager is None:
        from .manager import SuiteManager
        manager = SuiteManager(config, output=lambda *_: None)
    deps_log: list[str] = []

    def deps_output(msg: str) -> None:
        deps_log.append(str(msg))
        output(f"[update:deps] {msg}")   # live per-component visibility, not a JSON step of its own

    installer = Installer(config, manager=manager, output=deps_output)
    # Changed 2026-11-23: this step handed EVERY default tier to the installer, which refuses
    # to replace the env of a running service — so with the suite up (always, for the
    # dashboard's Update button) it refused, reported a rollback and never restarted. Now it
    # rebuilds only what needs it, and stops just the services on those envs first.
    if tiers:
        resync = list(tiers)          # the operator named tiers: re-sync exactly those
    else:
        plan = installer.resync_plan()
        for tier, lines in plan.items():
            for line in lines:
                deps_output(f"[{tier}] needs a rebuild — {line}")
        resync = list(plan)
    if not resync:
        record("deps", True, "every installed environment already matches this checkout — "
                             "nothing to rebuild")
    else:
        stopped = installer.services_for(resync)
        if stopped:
            # The restart step below brings the whole suite back up.
            deps_output(f"stopping {', '.join(stopped)} to rebuild their environments")
            if not manager.stop(stopped):
                manager.start(stopped)          # whatever did stop comes back on its old env
                record("deps", False, f"could not stop {', '.join(stopped)} to rebuild their "
                                      f"environments — nothing was rebuilt")
                return finish(False, reason="could not stop the services to rebuild")
        result = installer.update(resync, offline=offline, strict=strict)
        if strict:
            deps_ok = result.ok
        elif tiers:
            deps_ok = result.core_ok          # every tier the operator named must land
        else:
            # tiers picked here are graded like a default install: an optional one is best-effort
            deps_ok = result.preflight_ok and all(
                item.ok for item in result.components if item.tier == "core")
        missed = sorted({item.tier for item in result.components if not item.ok},
                        key=TIER_ORDER.index)
        if deps_ok:
            deps_message = f"re-synced {', '.join(resync)}" + (
                f" (optional {', '.join(missed)} did not rebuild — see the installer output)"
                if missed else "")
        else:
            deps_message = ("dependency re-sync failed — rolled back per the installer's journal"
                            + (f" ({deps_log[-1]})" if deps_log else ""))
        record("deps", deps_ok, deps_message)
        if not deps_ok:
            if stopped:
                # The installer rolled those envs back. Start their services again rather than
                # leave the dashboard down with no page to show this failure on.
                started = manager.start(stopped)
                record("restart", started,
                       f"started {', '.join(stopped)} again on the rolled-back environments"
                       if started else f"could not start {', '.join(stopped)} again")
            return finish(False, reason="post-pull dependency re-sync failed")

    # Discover a previously-generated launcher dir from the installer manifest when the
    # caller didn't pass one explicitly — the button-driven UI path (POST /api/update/run)
    # has no CLI flag to carry, so without this a launcher generated by `suitectl repair
    # --desktop-dir` would silently go stale on every button update forever.
    target_desktop_dir = desktop_dir
    if target_desktop_dir is None:
        from .manifest import Manifest
        recorded = Manifest.load(root).desktop_dir()
        target_desktop_dir = Path(recorded) if recorded else None

    if target_desktop_dir is not None:
        from .platform import make_desktop_integration
        integration = make_desktop_integration()
        try:
            generated = integration.generate_entries(root, target_desktop_dir)
            if not integration.supported:
                record("assets", True, f"no desktop integration on this OS ({integration.name})")
            else:
                record("assets", True, f"refreshed {len(generated)} launcher icon(s) at {target_desktop_dir}")
        except OSError as exc:
            record("assets", False, f"launcher icon refresh failed: {exc}")
    else:
        record("assets", True, "no launcher directory on record — nothing to refresh")

    restarted = manager.restart([])
    record("restart", restarted, "services restarted" if restarted else "restart reported a failure")
    return finish(restarted)


# --------------------------------------------------------------------------- #
# detached helper process — the running server must not kill its own updater #
# --------------------------------------------------------------------------- #
def spawn_detached_update(root: Path, *, extra_args: Iterable[str] = ()) -> int:
    """Fork+exec ``suitectl.py update`` fully detached (setsid + closed inherited FDs).

    Mirrors ``api/system.py``'s ``_fork_restart_observatory`` — the one other place a
    request handler starts something that will outlive (and, at its last step here,
    actually kill) the server answering the request. ``os.closerange`` drops the
    server's inherited listening sockets so the eventual port cleanup during restart
    only tears down the OLD server, never this detached child.
    """
    suitectl = root / "suitectl.py"
    # Mark the run as started BEFORE the fork (HUB-04): until the helper records its first step,
    # the file still held the PREVIOUS run's finished result, so a status poll in that window
    # showed the old outcome and re-enabled "Update now" mid-run. Written before the fork so it
    # can never land on top of a step the helper already recorded.
    started = {"started_at": time.time(), "finished_at": None, "running": True,
               "ok": None, "refused": False, "reason": None, "steps": []}
    _write_progress(root, started)
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            os.closerange(3, 256)
            os.chdir(str(root))
            time.sleep(0.2)
            os.execv(sys.executable, [sys.executable, str(suitectl), "update", *extra_args])
        except BaseException:
            os._exit(127)
    # Add the helper's pid so read_progress() can notice a helper that died before it started
    # (execv keeps the pid). Only while no step has landed yet — never over a real record — and
    # best-effort: the helper is already running, so a write error must not fail the request.
    try:
        current = read_progress(root) or {}
        if current.get("running") and not current.get("steps") and "pid" not in current:
            _write_progress(root, dict(started, pid=int(pid)))
    except OSError:
        pass
    return int(pid)
