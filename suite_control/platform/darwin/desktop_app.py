"""Native macOS HologramChat as an install step. Added 2026-11-11.

The suite installer builds the desktop client the user asked for on macOS: a SwiftUI /
AppKit app compiled from this checkout (agent_observatory/heads/platform/darwin) and
installed to ~/Applications/HologramChat.app. The build, ad-hoc signing, self-test,
backup/rollback and LaunchServices registration live in that package's own
``bin/heads install``; this module only runs it, streams its progress and reports the
outcome truthfully. Linux keeps its separate, unchanged ``bin/heads install`` flow.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

INSTALL_TIMEOUT_S = 1500   # cold Swift SDK module cache on an old Intel Mac + signing
# After the timeout the app installer is asked to stop (SIGTERM). If that lands inside its
# two-rename swap it finishes or rolls back first — up to two LaunchServices calls of 60 s
# each (heads/platform/darwin/control.py) — so it gets that long before it is killed.
STOP_GRACE_S = 150


class NativeDesktopClient:
    name = "HologramChat.app (native macOS)"
    supported = True

    def __init__(self, root: Path):
        self.root = Path(root)

    @staticmethod
    def present(root: Path) -> bool:
        return (Path(root) / "agent_observatory" / "heads" / "platform" / "darwin"
                / "control.py").is_file()

    @property
    def launcher(self) -> Path:
        return self.root / "agent_observatory" / "bin" / "heads"

    def install(self, output, timeout: float = INSTALL_TIMEOUT_S,
                stop_grace: float = STOP_GRACE_S) -> dict:
        if not os.access(self.launcher, os.X_OK):
            return {"ok": False, "detail": f"launcher missing or not executable: {self.launcher}"}
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        try:
            # encoding/errors named (MAC-030): with the locale default, one undecodable byte in
            # the compiler's output killed the reader thread and the real reason was lost.
            proc = subprocess.Popen([str(self.launcher), "install"], cwd=self.root, env=env,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                    errors="replace")
        except OSError as exc:
            return {"ok": False, "detail": f"could not run {self.launcher}: {exc}"}
        stdout: list[str] = []
        errors: list[str] = []

        def pump_stderr():
            for line in proc.stderr:
                line = line.rstrip()
                errors.append(line)
                output(f"[desktop] {line}")

        def pump_stdout():
            stdout.append(proc.stdout.read())
        readers = [threading.Thread(target=pump_stderr, daemon=True),
                   threading.Thread(target=pump_stdout, daemon=True)]
        for reader in readers:
            reader.start()
        timed_out = False
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # SIGTERM: the app installer turns it into an exception so its cleanup/rollback
            # run (heads/platform/darwin/control.py, MAC-029).
            timed_out = True
            proc.terminate()
            try:
                rc = proc.wait(timeout=stop_grace)
            except subprocess.TimeoutExpired:
                # It would not stop: kill it. What it had done by then cannot be known from
                # here, so nothing is claimed about the app (MAC-036: this branch used to say
                # "previous app, if any, kept" whatever had happened).
                proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
                return {"ok": False,
                        "detail": (f"timed out after {timeout:.0f}s and did not stop within "
                                   f"{stop_grace:.0f}s, so it was killed — whether the app was "
                                   "replaced is unknown; check with: agent_observatory/bin/heads "
                                   "status (the next install repairs an interrupted one)")}
        for reader in readers:
            reader.join(timeout=10)
        try:
            report = json.loads("".join(stdout) or "{}")
        except ValueError:
            report = {}
        if not isinstance(report, dict):
            report = {}
        if rc != 0 or not report.get("installed"):
            reason = next((e for e in reversed(errors) if e.startswith("heads:")), "") or f"exit {rc}"
            reason = reason.removeprefix("heads: ").strip()
            if timed_out:
                # The installer's OWN last word says what state it left (e.g. "install
                # interrupted by SIGTERM; nothing was changed …"); it is quoted, not guessed.
                reason = f"timed out after {timeout:.0f}s and was stopped: {reason}"
            return {"ok": False, "detail": reason, "report": report}
        build = report.get("build") or {}
        handler = (report.get("url_handler") or {}).get("registered")
        detail = (f"{report.get('app_home')} {build.get('version', '')} — built from this "
                  "checkout, ad-hoc signed (not notarized); hologramchat:// handler "
                  + ("registered" if handler else "NOT confirmed by LaunchServices"))
        if timed_out:
            # The stop request arrived while the app was being replaced; the installer
            # completed the replacement first and reported a finished install (MAC-036).
            detail += (f" (the {timeout:.0f}s time limit ran out while the app was being "
                       "replaced; the replacement was completed)")
        return {"ok": True, "report": report, "detail": detail}
