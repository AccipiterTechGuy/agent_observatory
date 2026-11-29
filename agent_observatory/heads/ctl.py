"""stop / restart / status / install for the heads app — run through agent_observatory/bin/heads.

The heads run straight from the repo (no installed copy), so a code change reaches them with ONE
command and no reinstall:

    agent_observatory/bin/heads restart [--station|--heads] [--config PATH]
        stop the running instance (SIGTERM -> its staged clean quit, which releases the microphone,
        outputs and hotkey grabs), wait for the instance lock to free, then start THIS checkout's
        package again in the presentation it was showing. The same action is POST
        /api/heads/restart (the Observatory HologramChat page) and the Station's Restart button.
    agent_observatory/bin/heads stop
    agent_observatory/bin/heads status            pid, command line, import path, entries (JSON)
    agent_observatory/bin/heads install [--retire-legacy-copy]
        write the menu entry + hologramchat: link handler (and refresh an opted-in autostart entry)
        so they run this checkout's launcher; --retire-legacy-copy also deletes the old
        ~/holo-head-station copy once nothing runs from it.

Only the instance lock decides "running" — the same lock app.py's SingleInstance holds — so this
never starts a second instance and never stops something that is not the heads.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time

from . import autostart
from .config import log_path, state_dir

LAUNCHER = autostart.LAUNCHER
# the retired installed copy (the old package's install.sh copied it here until 2026-10-25);
# `install --retire-legacy-copy` removes it, nothing else touches it
LEGACY_COPY = os.path.expanduser("~/holo-head-station")
# what a restarted instance needs from the desktop session; copied from the instance being
# replaced when the caller (e.g. the Observatory service) does not carry it itself
SESSION_ENV = ("DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS",
               "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP",
               "PULSE_SERVER", "WAYLAND_DISPLAY")
STOP_TIMEOUT_S = 15.0       # the app forces its own exit 6 s after SIGTERM (app.force_exit)
START_TIMEOUT_S = 25.0


def lock_path() -> str:
    return os.path.join(state_dir(), "instance.lock")


def running_pid() -> int:
    """The pid holding the instance lock; 0 when the lock is free."""
    import fcntl   # POSIX-only, imported where used (tests/test_platform_import_isolation.py)
    try:
        fh = open(lock_path(), "r", encoding="utf-8")
    except FileNotFoundError:
        return 0
    with fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            txt = fh.read().strip()
            return int(txt) if txt.isdigit() else -1
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return 0


def _proc_read(pid: int, name: str) -> bytes:
    try:
        with open(f"/proc/{pid}/{name}", "rb") as fh:
            return fh.read()
    except OSError:
        return b""


def _proc_env(pid: int) -> dict:
    out = {}
    for item in _proc_read(pid, "environ").split(b"\0"):
        k, sep, v = item.partition(b"=")
        if sep:
            out[k.decode(errors="replace")] = v.decode(errors="replace")
    return out


def _presentation(pid: int) -> dict:
    try:
        with open(os.path.join(state_dir(), "presentation.json"), encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if int(d.get("pid") or 0) == pid else {}


def process_info(pid: int) -> dict:
    """Where a running instance really runs from: its argv, cwd and import path."""
    if pid <= 0:
        return {}
    env = _proc_env(pid)
    try:
        cwd = os.readlink(f"/proc/{pid}/cwd")
    except OSError:
        cwd = ""
    pres = _presentation(pid)
    return {"pid": pid,
            "cmdline": [a.decode(errors="replace")
                        for a in _proc_read(pid, "cmdline").split(b"\0") if a],
            "cwd": cwd, "pythonpath": env.get("PYTHONPATH", ""),
            "package": pres.get("package", ""), "mode": pres.get("mode", ""),
            "env": {k: env[k] for k in SESSION_ENV if k in env}}


def stop(timeout: float = STOP_TIMEOUT_S) -> dict:
    pid = running_pid()
    if pid == 0:
        return {"stopped": False, "was_running": False}
    if pid < 0:
        return {"stopped": False, "was_running": True,
                "error": f"{lock_path()} is held but names no pid"}
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running_pid() == 0:
            return {"stopped": True, "was_running": True, "pid": pid, "forced": False}
        time.sleep(0.2)
    # the app's own 6 s force-exit did not fire: a stuck process must not keep the microphone
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    for _ in range(25):
        if running_pid() == 0:
            return {"stopped": True, "was_running": True, "pid": pid, "forced": True}
        time.sleep(0.2)
    return {"stopped": False, "was_running": True, "pid": pid,
            "error": f"pid {pid} still holds the instance lock after SIGKILL"}


def _config_arg(cmdline: list) -> list:
    """The `--config PATH` a running instance was started with (QA instances), so a restart
    comes back as the same instance and not as the operator's default config."""
    for i, arg in enumerate(cmdline):
        if arg == "--config" and i + 1 < len(cmdline):
            return ["--config", cmdline[i + 1]]
        if arg.startswith("--config="):
            return ["--config", arg.split("=", 1)[1]]
    return []


def start(mode: str = "", session_env: dict | None = None,
          timeout: float = START_TIMEOUT_S, extra: list | None = None) -> dict:
    """Start this checkout's launcher detached and wait until it holds the instance lock."""
    env = dict(os.environ)
    for k, v in (session_env or {}).items():
        env.setdefault(k, v)
    env.pop("PYTHONPATH", None)          # bin/heads sets it to THIS checkout only
    argv = ([LAUNCHER] + list(extra or [])
            + ([f"--{mode}"] if mode in ("heads", "station") else []))
    os.makedirs(state_dir(), exist_ok=True)
    out_path = os.path.join(state_dir(), "launcher.out")
    # truncated per start: the app's log handler mirrors to stderr, so appending would grow a
    # second full copy of heads.log; this file only has to hold what one run printed before
    # (or outside) logging — a crash at import time, a GTK abort
    with open(out_path, "wb") as out:
        out.write(f"\n--- {time.strftime('%Y-%m-%d %H:%M:%S')} {' '.join(argv)}\n".encode())
        out.flush()
        child = subprocess.Popen(argv, cwd=os.path.expanduser("~"), env=env,
                                 stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                 start_new_session=True, close_fds=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = running_pid()
        if pid == child.pid:
            return {"started": True, **process_info(pid)}
        rc = child.poll()
        if rc is not None:
            return {"started": False, "exit_code": rc, "argv": argv,
                    "error": f"the launcher exited {rc} — see {out_path} and {log_path()}"}
        time.sleep(0.25)
    return {"started": False, "argv": argv, "pid": child.pid,
            "error": f"no instance lock after {timeout:.0f}s — see {log_path()}"}


def restart(mode: str = "", config: str = "") -> dict:
    pid = running_pid()
    before = process_info(pid) if pid > 0 else {}
    mode = mode or before.get("mode") or ""
    stopped = stop()
    if stopped.get("was_running") and not stopped.get("stopped"):
        return {"ok": False, "stop": stopped, "error": stopped.get("error")}
    extra = ["--config", config] if config else _config_arg(before.get("cmdline") or [])
    started = start(mode, before.get("env"), extra=extra)
    return {"ok": bool(started.get("started")), "before": before, "stop": stopped,
            "start": started}


def _is_linked_worktree(path: str) -> bool:
    """A train/crew worktree: its .git is a file. Entries pointing there die with the worktree."""
    probe = os.path.abspath(path)
    while probe != os.path.dirname(probe):
        git = os.path.join(probe, ".git")
        if os.path.exists(git):
            return os.path.isfile(git)
        probe = os.path.dirname(probe)
    return False


def legacy_copy_state() -> dict:
    present = os.path.isdir(LEGACY_COPY)
    looks_legacy = (os.path.exists(os.path.join(LEGACY_COPY, "bin", "desktop-head"))
                    and os.path.exists(os.path.join(LEGACY_COPY, "desktop_head", "app.py")))
    pid = running_pid()
    info = process_info(pid) if pid > 0 else {}
    in_use = bool(info) and (LEGACY_COPY in info.get("pythonpath", "")
                             or any(LEGACY_COPY in a for a in info.get("cmdline", [])))
    return {"path": LEGACY_COPY, "present": present, "looks_legacy": looks_legacy,
            "in_use": in_use}


def install(retire_legacy_copy: bool = False) -> dict:
    out = {"launcher": LAUNCHER,
           "desktop_entry": autostart.install_desktop_entry(LAUNCHER),
           "url_handler": autostart.install_url_handler(LAUNCHER),
           "desktop_shortcut": autostart.install_desktop_shortcut(LAUNCHER),
           "autostart": "unchanged (off)"}
    if autostart.is_autostart():
        out["autostart"] = autostart.set_autostart(True, LAUNCHER) + " (refreshed)"
    if _is_linked_worktree(LAUNCHER):
        out["warning"] = ("this launcher is inside a git worktree; the entries stop working "
                          "when it is removed — run install from the main checkout")
    legacy = legacy_copy_state()
    if retire_legacy_copy and legacy["present"]:
        if not legacy["looks_legacy"]:
            legacy["retired"] = False
            legacy["error"] = "not the old installed copy (no bin/desktop-head + desktop_head/)"
        elif legacy["in_use"]:
            legacy["retired"] = False
            legacy["error"] = "the running instance still imports from it — restart first"
        else:
            shutil.rmtree(LEGACY_COPY)
            legacy["retired"] = True
            legacy["present"] = False
    out["legacy_copy"] = legacy
    return out


def status() -> dict:
    pid = running_pid()
    info = process_info(pid) if pid > 0 else {}
    info.pop("env", None)
    apps = autostart.applications_dir()
    return {"running": pid > 0, "pid": pid, **({"process": info} if info else {}),
            "launcher": LAUNCHER, "log": log_path(),
            "desktop_entry_runs": autostart.entry_launcher(
                os.path.join(apps, autostart.DESKTOP_ID + ".desktop")),
            "url_handler_runs": autostart.entry_launcher(
                os.path.join(apps, autostart.URL_HANDLER_ID + ".desktop")),
            "autostart": autostart.is_autostart(),
            "legacy_copy": legacy_copy_state()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="heads", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("restart", "start"):
        p = sub.add_parser(name)
        g = p.add_mutually_exclusive_group()
        g.add_argument("--station", action="store_true")
        g.add_argument("--heads", action="store_true")
        p.add_argument("--config", default="",
                       help="config.json to run with (QA); restart keeps the running one's")
    sub.add_parser("stop")
    sub.add_parser("status")
    p = sub.add_parser("install")
    p.add_argument("--retire-legacy-copy", action="store_true")
    a = ap.parse_args(argv)
    mode = "station" if getattr(a, "station", False) else (
        "heads" if getattr(a, "heads", False) else "")
    if a.cmd == "restart":
        res = restart(mode, a.config)
        ok = res["ok"]
    elif a.cmd == "start":
        if running_pid():
            res = {"started": False, "error": "already running — use restart", **status()}
        else:
            res = start(mode, extra=["--config", a.config] if a.config else None)
        ok = bool(res.get("started"))
    elif a.cmd == "stop":
        res = stop()
        ok = bool(res.get("stopped") or not res.get("was_running"))
    elif a.cmd == "install":
        res = install(a.retire_legacy_copy)
        ok = not res["legacy_copy"].get("error")
    else:
        res = status()
        ok = True
    print(json.dumps(res, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    # Changed 2026-11-11: on macOS the same verbs drive the native client.
    from heads.platform import native_entry
    _native = native_entry()
    sys.exit(_native(sys.argv[1:]) if _native is not None else main())
