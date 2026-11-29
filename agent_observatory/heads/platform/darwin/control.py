"""Build/install/lifecycle for the native Mac client. Added 2026-11-10, reworked 2026-11-11.

No GTK, Linux desktop entries, root privileges, or downloaded app wrappers. The AppKit
executable is compiled from this checkout with Apple's tools, ad-hoc signed (NOT
notarized), self-tested, then swapped into ~/Applications with a backup that is restored
if any later step fails.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import fcntl
import hashlib
import json
import os
import plistlib
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil

from heads.config import config_path, log_path, state_dir
from heads.ipc import parse_activation_url, send_request, socket_path
from . import toolchain

SOURCE = Path(__file__).resolve().parent
OBS = SOURCE.parents[2]
SUITE = OBS.parent
PRODUCT = "agent_observatory_clone-native-mac"
BUNDLE_ID = "com.accipitertechguy.hologramchat"
VERSION = "0.1.0"
BUILD = "1"
SWIFT_SOURCES = ("Model.swift", "Audio.swift", "Views.swift", "HologramChat.swift")
COMPILE_TIMEOUT_S = 1200
INSTALL_TIMEOUT_S = COMPILE_TIMEOUT_S + 180
START_TIMEOUT_S = 30
BRIDGE_MODULE = "heads.platform.darwin.bridge"
_LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/"
               "LaunchServices.framework/Support/lsregister")


#: Parent of the per-user activation-socket folder used when the state path is too long for
#: a socket name. A module constant so tests can point it at a private temporary folder
#: instead of the real, shared ``/tmp/hologramchat-<uid>`` (MAC-034 → fixed in MAC-037).
SOCKET_DIR_ROOT = Path("/tmp")


def _private_dir(directory: Path, create: bool) -> None:
    if create:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return  # client side: nothing can be listening there
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise RuntimeError(f"Unsafe activation socket directory: {directory}")


def activation_socket_path(state, create=False):
    path = socket_path(state)
    if len(os.fsencode(path)) < 100:
        return path
    # Darwin's sun_path is 104 bytes and the user state path can be longer. Use a
    # UID-owned 0700 directory, verified by server AND client, never a public name.
    directory = SOCKET_DIR_ROOT / f"hologramchat-{os.getuid()}"
    _private_dir(directory, create)
    digest = hashlib.sha256(os.fsencode(os.path.realpath(state))).hexdigest()[:20]
    return str(directory / (digest + ".sock"))


def app_path() -> Path:
    return Path(os.environ.get("HOLO_MAC_APP_DIR", str(Path.home() / "Applications"))) / "HologramChat.app"


def _origin(app: Path | None = None) -> dict:
    try:
        data = json.loads(((app or app_path()) / "Contents/Resources/origin.json").read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def source_digest() -> str:
    digest = hashlib.sha256()
    for name in SWIFT_SOURCES:
        digest.update(name.encode() + b"\0" + (SOURCE / name).read_bytes() + b"\0")
    return digest.hexdigest()


def url_handler_bundle() -> str | None:
    """Bundle id LaunchServices opens hologramchat:// with; "" none; None unknown."""
    try:
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ls = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreServices.framework/CoreServices")
        utf8 = 0x08000100
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        ls.LSCopyDefaultHandlerForURLScheme.restype = ctypes.c_void_p
        ls.LSCopyDefaultHandlerForURLScheme.argtypes = [ctypes.c_void_p]
        scheme = cf.CFStringCreateWithCString(None, b"hologramchat", utf8)
        handler = ls.LSCopyDefaultHandlerForURLScheme(scheme)
        cf.CFRelease(scheme)
        if not handler:
            return ""
        buf = ctypes.create_string_buffer(512)
        ok = cf.CFStringGetCString(handler, buf, len(buf), utf8)
        cf.CFRelease(handler)
        return buf.value.decode() if ok else None
    except (OSError, AttributeError, UnicodeDecodeError):
        return None


def running_pid() -> int:
    """PID of THIS checkout's bridge holding the instance lock, else 0."""
    try:
        with open(Path(state_dir()) / "instance.lock") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return 0
            except BlockingIOError:
                pid = int(fh.read().strip())
        process = psutil.Process(pid)
        if BRIDGE_MODULE not in process.cmdline():
            return 0
        if Path(process.cwd()).resolve() != OBS.resolve():
            return 0
        return pid
    except (OSError, ValueError, psutil.Error):
        return 0


def _presentation(pid: int) -> dict:
    if not pid:
        return {}
    try:
        data = json.loads((Path(state_dir()) / "presentation.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("pid") == pid else {}


def status() -> dict:
    app = app_path()
    origin = _origin(app)
    binary = app / "Contents/MacOS/HologramChat"
    installed = (origin.get("product") == PRODUCT and origin.get("obs") == str(OBS)
                 and binary.is_file() and os.access(binary, os.X_OK))
    pid = running_pid()
    presentation = _presentation(pid)
    process = {}
    if pid:
        try:
            process = {"cmdline": psutil.Process(pid).cmdline()}
        except psutil.Error:
            process = {}
    handler = url_handler_bundle()
    try:
        current = source_digest()
    except OSError:
        current = ""
    launcher = str(OBS / "bin/heads")
    modules = [{"module": name, "present": (SOURCE / name).is_file()} for name in SWIFT_SOURCES]
    return {
        "ok": True, "platform": "macos-native", "installed": installed,
        "app_home": str(app), "package_dir": str(OBS / "heads"),
        "launcher": launcher, "desktop_entry": app.is_dir(),
        "desktop_entry_runs": launcher if installed else "",
        "autostart_on": False, "running": bool(pid), "pid": pid, "process": process,
        "runs_this_checkout": bool(pid and presentation.get("package") == str(OBS / "heads")),
        "presentation": presentation,
        "url_handler": {"id": BUNDLE_ID, "handler": handler,
                        "registered": bool(installed and handler
                                           and handler.lower() == BUNDLE_ID.lower())},
        "build": {"version": origin.get("version", ""), "built_at": origin.get("built_at", ""),
                  "signing": "ad-hoc (local build, not notarized)",
                  "up_to_date": bool(installed and current
                                     and origin.get("source_sha256") == current)},
        "runtime_modules": modules,
        "runtime_modules_missing": [m["module"] for m in modules if not m["present"]],
        "config_path": config_path(), "log_path": log_path(),
        "launch_command": launcher + " --station",
        "restart_command": launcher + " restart",
        "install_command": launcher + " install",
    }


def _run(argv, timeout, out, what):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{what} timed out after {timeout}s") from exc
    if done.returncode:
        tail = "\n".join((done.stdout + done.stderr).strip().splitlines()[-25:])
        raise RuntimeError(f"{what} failed (exit {done.returncode}):\n{tail}")
    return done


class InstallInterrupted(RuntimeError):
    """A termination signal arrived while installing; raised so cleanup and rollback run."""


class _TerminationGuard:
    """Turn SIGTERM/SIGHUP into :class:`InstallInterrupted` for the length of an install.

    Added 2026-11-11 (MAC-029). Python's default action for both signals ends the process at
    once, skipping every ``finally``: the suite installer's timeout (``proc.terminate()``) or a
    closed terminal mid-compile left ``.hologramchat-build-*`` and an orphaned ``swiftc``
    behind, and a kill during the swap left ``.HologramChat.previous.app``, after which every
    later install refused. Raising instead lets ``subprocess.run`` kill its child and the
    ``finally``/rollback below run.

    Only the first signal raises (cleanup must not be interrupted in turn), and none raises
    inside :meth:`shielded` — the two-rename swap is finished or rolled back, never abandoned.
    Handlers can only be set from the main thread; elsewhere this is a no-op.
    """

    SIGNALS = (signal.SIGTERM, signal.SIGHUP)

    def __init__(self):
        self.pending = 0
        self._raised = False
        self._shield = 0
        self._previous: dict = {}

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            for signum in self.SIGNALS:
                self._previous[signum] = signal.signal(signum, self._on_signal)
        return self

    def __exit__(self, *exc_info):
        for signum, handler in self._previous.items():
            signal.signal(signum, handler)
        self._previous.clear()
        return False

    def _on_signal(self, signum, frame):
        self.pending = signum
        if self._shield or self._raised:
            return
        self._raised = True
        raise InstallInterrupted(f"install interrupted by {signal.Signals(signum).name}; "
                                 "nothing was changed (the previous app, if any, is still in place)")

    @contextlib.contextmanager
    def shielded(self):
        self._shield += 1
        try:
            yield
        finally:
            self._shield -= 1

    def settle(self) -> None:
        """The install is complete: a later signal is recorded but no longer raises (the
        "nothing was changed" message would be untrue)."""
        self._raised = True


@contextlib.contextmanager
def _install_lock():
    """One install at a time. The kernel drops the lock when the holder dies, however it dies,
    so while it is held any build folder or backup found on disk belongs to a dead install."""
    path = Path(state_dir()) / "install.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another HologramChat install is already running; "
                               "wait for it to finish, then retry") from None
        yield


def _recover_interrupted_install(app: Path, backup: Path, out) -> None:
    """Undo what a KILLED install left behind. Call with :func:`_install_lock` held.

    Added 2026-11-11 (MAC-029). SIGKILL (the dashboard's install timeout, a power loss) cannot
    be caught, so the leftovers are repaired by the NEXT install instead of making it refuse:

    * ``.hologramchat-build-*`` folders are staging areas only — removed;
    * a ``.HologramChat.previous.app`` this installer made (its ``origin.json`` says so) is the
      app that was being replaced. If no app is in place the swap was cut between its two
      renames: put it back. If one is, the new app landed (it was signed and self-tested
      before the swap): the backup is obsolete — remove it.

    A backup this installer did not make is never touched; the install still refuses.
    """
    for stale in sorted(app.parent.glob(".hologramchat-build-*")):
        if stale.is_dir() and not stale.is_symlink():
            shutil.rmtree(stale, ignore_errors=True)
            out(f"[heads] removed a build folder left by an interrupted install: {stale.name}")
    if not (backup.exists() or backup.is_symlink()):
        return
    if backup.is_symlink() or not backup.is_dir() or _origin(backup).get("product") != PRODUCT:
        raise RuntimeError("A previous install backup exists that this installer did not make; "
                           f"inspect or remove it, then retry: {backup}")
    if not (app.exists() or app.is_symlink()):
        backup.rename(app)
        out("[heads] an earlier install was interrupted while replacing the app; "
            "the previous HologramChat was put back")
    else:
        shutil.rmtree(backup)
        out("[heads] removed the backup left by an earlier interrupted install")


def install(out=print) -> dict:
    if sys.version_info < (3, 11):
        raise RuntimeError(f"Python {sys.version.split()[0]} cannot run the HologramChat bridge "
                           "(needs >= 3.11). Run ./setup.sh so bin/heads uses the suite controller.")
    app = app_path()
    if app.exists() and _origin(app).get("product") != PRODUCT:
        raise RuntimeError(f"Refusing to replace an unrelated application at {app}")
    with _TerminationGuard() as guard, _install_lock():
        return _install(out, guard, app)


def _install(out, guard: _TerminationGuard, app: Path) -> dict:
    backup = app.with_name(".HologramChat.previous.app")
    app.parent.mkdir(parents=True, exist_ok=True)
    _recover_interrupted_install(app, backup, out)
    compiler = toolchain.swiftc()
    work = Path(tempfile.mkdtemp(prefix=".hologramchat-build-", dir=app.parent))
    try:
        staging = work / "HologramChat.app"
        resources = staging / "Contents/Resources"
        binary = staging / "Contents/MacOS/HologramChat"
        resources.mkdir(parents=True)
        binary.parent.mkdir()
        sources = [SOURCE / name for name in SWIFT_SOURCES]
        argv, notes = toolchain.build_command(compiler, sources, binary, work)
        for note in notes:
            out(f"[heads] {note}")
        out("[heads] compiling the native Mac client (the first build on this Mac rebuilds "
            "Apple's SDK module cache and can take several minutes)…")
        started = time.monotonic()
        done = subprocess.run(argv, capture_output=True, text=True, timeout=COMPILE_TIMEOUT_S,
                              stdin=subprocess.DEVNULL)
        build_log = Path(state_dir()) / "native-build.log"
        build_log.parent.mkdir(parents=True, exist_ok=True)
        build_log.write_text(f"$ {' '.join(argv)}\nexit {done.returncode}\n{done.stdout}{done.stderr}")
        if done.returncode:
            errors = [line for line in (done.stdout + done.stderr).splitlines() if "error:" in line]
            raise RuntimeError("Swift build failed; full log: " + str(build_log) + "\n"
                               + "\n".join(errors[:15]))
        out(f"[heads] compiled in {time.monotonic() - started:.0f}s")
        metadata = {"product": PRODUCT, "version": VERSION, "build": BUILD, "obs": str(OBS),
                    "python": sys.executable, "python_version": sys.version.split()[0],
                    "state": state_dir(), "config": config_path(),
                    "source_sha256": source_digest(),
                    "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "toolchain": toolchain.describe(compiler)}
        (resources / "origin.json").write_text(json.dumps(metadata, indent=2) + "\n")
        info = {"CFBundleIdentifier": BUNDLE_ID, "CFBundleName": "HologramChat",
                "CFBundleDisplayName": "HologramChat", "CFBundleExecutable": "HologramChat",
                "CFBundlePackageType": "APPL", "CFBundleShortVersionString": VERSION,
                "CFBundleVersion": BUILD, "LSMinimumSystemVersion": toolchain.MIN_MACOS,
                "LSApplicationCategoryType": "public.app-category.productivity",
                "NSHighResolutionCapable": True,
                "NSHumanReadableCopyright": "Copyright (C) 2026 AccipiterTechGuy. GPL-3.0-only. "
                                            "Third-party voice models keep their own licences.",
                "NSMicrophoneUsageDescription": (
                    "HologramChat records only while you hold Talk or keep a voice channel open. "
                    "Audio goes to your local Observatory voice service on this Mac."),
                "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
                "CFBundleURLTypes": [{"CFBundleURLName": BUNDLE_ID,
                                      "CFBundleURLSchemes": ["hologramchat"]}]}
        (staging / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
        _run(["/usr/bin/codesign", "--force", "--sign", "-", "--timestamp=none", str(staging)],
             120, out, "ad-hoc code signing")
        _run(["/usr/bin/codesign", "--verify", "--strict", str(staging)], 120, out,
             "signature verification")
        selftest = _run([str(binary), "--self-test"], 30, out, "native self-test")
        out("[heads] " + (selftest.stdout.strip().splitlines() or ["self-test passed"])[-1])
        was_running = running_pid()
        if was_running:
            out("[heads] stopping the running HologramChat so it can be replaced…")
            stop()
        # The swap is never abandoned half-way: a termination signal that arrives inside it is
        # held until the new app is in place (or the old one is back).
        with guard.shielded():
            if app.exists():
                app.rename(backup)
            try:
                staging.rename(app)
                _run([_LSREGISTER, "-f", str(app)], 60, out, "LaunchServices registration")
            except BaseException:
                if app.exists():
                    shutil.rmtree(app)
                if backup.exists():
                    backup.rename(app)
                    _run([_LSREGISTER, "-f", str(app)], 60, out, "LaunchServices re-registration")
                raise
            if backup.exists():
                shutil.rmtree(backup)
        guard.settle()      # the new app is in place: from here a signal changes nothing
        if guard.pending:
            out("[heads] a termination signal arrived while the app was being replaced; "
                "the replacement was completed first")
        out(f"[heads] native HologramChat {VERSION} installed: {app}")
        out("[heads] built locally from this checkout; ad-hoc signed, not Apple-notarized.")
        result = status()
        result["was_running"] = bool(was_running)
        if not result["url_handler"]["registered"]:
            out("[heads] note: LaunchServices does not report HologramChat as the hologramchat:// "
                f"handler yet (reports {result['url_handler']['handler']!r}); "
                "`heads --station` still works.")
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


def stop(timeout: float = 15.0) -> dict:
    pid = running_pid()
    if not pid:
        return {"stopped": False, "was_running": False}
    native = _presentation(pid).get("native_pid") or 0
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not running_pid():
            break
        time.sleep(0.1)
    else:
        # Never force-kill: the PID is verified, but a hung quit needs a human look.
        raise RuntimeError(f"HologramChat (pid {pid}) did not exit within {timeout:.0f}s; "
                           "refusing a forced stop")
    app_exited = True
    if native:
        try:
            proc = psutil.Process(native)
            if Path(proc.exe()).resolve().is_relative_to(app_path().resolve()):
                app_exited = _wait_gone(proc, deadline)
        except (psutil.Error, OSError, ValueError):
            pass
    return {"stopped": True, "was_running": True, "pid": pid, "app_exited": app_exited}


def _wait_gone(proc, deadline) -> bool:
    try:
        proc.wait(timeout=max(0.5, deadline - time.monotonic()))
        return True
    except psutil.TimeoutExpired:
        return False


def _launch(intent: dict) -> dict:
    if not status()["installed"]:
        raise RuntimeError("Native app not installed for this checkout; run: "
                           f"{OBS / 'bin/heads'} install")
    target = "station" if intent["cmd"] in ("present", "station") else intent["cmd"]
    url = f"hologramchat://{target}" + (f"?nonce={intent['nonce']}" if intent.get("nonce") else "")
    subprocess.run(["/usr/bin/open", "-a", str(app_path()), url], check=True, timeout=30,
                   stdin=subprocess.DEVNULL)
    deadline = time.monotonic() + START_TIMEOUT_S
    while time.monotonic() < deadline:
        pid = running_pid()
        if pid:
            return {"started": True, "pid": pid, "mode": target}
        time.sleep(0.2)
    return {"started": False, "error": "HologramChat opened but its controller did not start; "
                                       f"see {Path(state_dir()) / 'heads.log'}"}


def main(argv=None) -> int:
    args = list(argv or [])
    verbs = ("install", "status", "start", "stop", "restart")
    command = args.pop(0) if args and args[0] in verbs else ""
    parser = argparse.ArgumentParser(prog="heads")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--station", action="store_true")
    group.add_argument("--heads", action="store_true")
    group.add_argument("--activate-url")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--retire-legacy-copy", action="store_true", help=argparse.SUPPRESS)
    opts = parser.parse_args(args)
    try:
        if opts.selftest:
            binary = app_path() / "Contents/MacOS/HologramChat"
            done = subprocess.run([str(binary), "--self-test"], timeout=30)
            return done.returncode
        if command == "install":
            print(json.dumps(install(out=lambda line: print(line, file=sys.stderr, flush=True)),
                             indent=2))
            return 0
        if command == "status":
            print(json.dumps(status(), indent=2))
            return 0
        if command == "stop":
            print(json.dumps(stop(), indent=2))
            return 0
        intent = parse_activation_url(opts.activate_url) if opts.activate_url else {
            "cmd": "heads" if opts.heads else "station" if opts.station else "present"}
        if command == "restart":
            previous = status().get("presentation", {}).get("mode", "station")
            if intent["cmd"] == "present":
                intent["cmd"] = previous if previous in ("heads", "station") else "station"
            stop()
        elif command == "start" and running_pid():
            print(json.dumps({"started": False, "error": "already running — use restart"}))
            return 1
        if running_pid():
            reply = send_request(activation_socket_path(state_dir()),
                                 {**intent, "source": "launcher"})
            print(json.dumps(reply))
            return 0 if reply.get("ok") else 1
        result = _launch(intent)
        print(json.dumps(result))
        return 0 if result.get("started") else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"heads: {exc}", file=sys.stderr)
        return 1
