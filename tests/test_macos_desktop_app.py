"""Native desktop client step of `suitectl install` (macOS HologramChat.app). Added 2026-11-11.

OS-independent: the client is faked at the factory seam, so these run on Linux CI too, and the
real factory is checked to return None on Linux and for roots without the client's sources.
"""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from suite_control.config import load_config
from suite_control.install import Component, ComponentResult, Installer

NOW = "2026-11-11T00:00:00+0000"
ROOT = Path(__file__).resolve().parents[1]


def _installer(root: Path, lines: list[str]) -> Installer:
    config = load_config(root, environ={"PATH": os.environ.get("PATH", "")})
    return Installer(config, output=lines.append)


def _core(root: Path) -> Component:
    req = root / "core-requirements.txt"
    req.write_text("", encoding="utf-8")
    return Component("core-x", "core", None, root / ".venv", req, (), optional=False)


class _Client:
    name = "Fake.app"

    def __init__(self, ok: bool):
        self.ok, self.calls = ok, 0

    def install(self, output):
        self.calls += 1
        output("[heads] compiling…")
        return {"ok": self.ok, "detail": "built" if self.ok else "Swift build failed; see log"}


def _setup(tmp_path, monkeypatch, client, core_ok=True):
    lines: list[str] = []
    installer = _installer(tmp_path, lines)
    core = _core(tmp_path)
    monkeypatch.setattr(installer, "select", lambda tiers=None: [core])
    monkeypatch.setattr(installer, "preflight", lambda tiers=None: [])
    monkeypatch.setattr(installer, "install_tier", lambda comps, *, offline, now: [
        ComponentResult(c.key, c.tier, core_ok, "installed" if core_ok else "failed") for c in comps])
    monkeypatch.setattr("suite_control.install.make_native_desktop_client", lambda root: client)
    return installer, lines


def test_default_install_builds_the_native_client_after_core(tmp_path, monkeypatch):
    client = _Client(True)
    installer, lines = _setup(tmp_path, monkeypatch, client)
    result = installer.install(now=NOW)
    assert client.calls == 1 and result.ok and result.desktop["ok"]
    assert installer.manifest.data["desktop_client"]["ok"] is True
    assert not any(line.startswith(("WARN", "ERROR")) for line in lines)


def test_desktop_failure_is_loud_but_does_not_fail_core(tmp_path, monkeypatch):
    client = _Client(False)
    installer, lines = _setup(tmp_path, monkeypatch, client)
    result = installer.install(now=NOW)
    assert result.core_ok and not result.ok, "--strict must see it; the default exit stays 0"
    tail = lines[next(i for i, l in enumerate(lines) if l.startswith("WARN: the native HologramChat")):]
    assert "Swift build failed" in tail[0] and tail[-1].endswith("agent_observatory/bin/heads install")
    assert installer.manifest.data["desktop_client"]["ok"] is False


def test_no_desktop_build_when_core_failed_offline_opted_out_or_not_requested(tmp_path, monkeypatch):
    client = _Client(True)
    installer, _ = _setup(tmp_path, monkeypatch, client, core_ok=False)
    assert installer.install(now=NOW).desktop is None
    installer, _ = _setup(tmp_path, monkeypatch, client)
    assert installer.install(now=NOW, with_desktop=False).desktop is None
    assert installer.install(now=NOW, offline=True).desktop is None
    voice = Component("voice-x", "voice", None, tmp_path / ".v", tmp_path / "core-requirements.txt", ())
    monkeypatch.setattr(installer, "select", lambda tiers=None: [voice])
    assert installer.install(["voice"], now=NOW).desktop is None, "--tier voice did not ask for it"
    assert client.calls == 0


def test_linux_has_no_native_client_and_fixture_roots_have_none(tmp_path):
    code = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        import suite_control.platform as p   # psutil must load for the real OS first
        sys.platform = "linux"
        p.current_os.cache_clear()
        assert p.make_native_desktop_client(Path({str(ROOT)!r})) is None
        assert not [m for m in sys.modules if m.startswith("suite_control.platform.darwin")]
        print("ok")
    """)
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                          timeout=60, env={**os.environ, "PYTHONPATH": str(ROOT)})
    assert done.returncode == 0 and done.stdout.strip() == "ok", done.stderr
    if sys.platform == "darwin":
        from suite_control.platform import make_native_desktop_client
        assert make_native_desktop_client(tmp_path) is None
        assert make_native_desktop_client(ROOT) is not None


def test_darwin_client_reports_a_failed_build_truthfully(tmp_path):
    if sys.platform != "darwin":
        import pytest
        pytest.skip("Darwin module")
    from suite_control.platform.darwin.desktop_app import NativeDesktopClient
    launcher = tmp_path / "agent_observatory" / "bin" / "heads"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\necho '[heads] compiling' >&2\necho 'heads: Swift build failed' >&2\n"
                        "echo '{}'\nexit 1\n")
    launcher.chmod(0o755)
    seen: list[str] = []
    out = NativeDesktopClient(tmp_path).install(seen.append, timeout=30)
    assert out == {"ok": False, "detail": "Swift build failed", "report": {}}
    assert seen == ["[desktop] [heads] compiling", "[desktop] heads: Swift build failed"]


def test_darwin_client_keeps_the_reason_when_the_output_is_not_valid_utf8(tmp_path):
    """MAC-030: the reader decoded with the locale default and no error handler, so ONE
    undecodable byte in the compiler's output killed the reader thread — every later line,
    including the `heads:` reason, was lost and the step reported a bare "exit 1"."""
    if sys.platform != "darwin":
        import pytest
        pytest.skip("Darwin module")
    from suite_control.platform.darwin.desktop_app import NativeDesktopClient
    launcher = tmp_path / "agent_observatory" / "bin" / "heads"
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(b"#!/bin/sh\n"
                         b"printf '[heads] warning: bad byte \\377 in a path\\n' >&2\n"
                         b"printf 'heads: Swift build failed \\342\\200\\224 see the log\\n' >&2\n"
                         b"echo '{}'\nexit 1\n")
    launcher.chmod(0o755)
    seen: list[str] = []
    out = NativeDesktopClient(tmp_path).install(seen.append, timeout=30)
    assert out["ok"] is False
    assert out["detail"] == "Swift build failed \u2014 see the log"      # the real reason survived
    assert len(seen) == 2 and seen[0].startswith("[desktop] [heads] warning: bad byte ")
    assert "\ufffd" in seen[0]                                           # replaced, not fatal


# ---- MAC-036: what a TIMEOUT reports. The branch used to answer "timed out … (previous app,
# if any, kept)" unconditionally — untrue when the stop request landed inside the installer's
# swap, which then completes the NEW install and exits 0.
def _timeout_launcher(tmp_path, on_term: str):
    """A stand-in `bin/heads` that is still busy when the time limit runs out, and then reacts
    to SIGTERM the way `on_term` (shell) says."""
    if sys.platform != "darwin":
        import pytest
        pytest.skip("Darwin module")
    from suite_control.platform.darwin.desktop_app import NativeDesktopClient
    launcher = tmp_path / "agent_observatory" / "bin" / "heads"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("#!/bin/sh\n" + on_term + "\n", encoding="utf-8")
    launcher.chmod(0o755)
    return NativeDesktopClient(tmp_path)


_BUSY = "sleep 60 & busy=$!\nwait $busy\n"      # wait is interrupted by the trap at once


def test_a_timeout_that_lands_in_the_swap_reports_the_completed_install(tmp_path):
    client = _timeout_launcher(tmp_path, (
        "trap 'kill $busy; "
        "echo \"[heads] a termination signal arrived while the app was being replaced; "
        "the replacement was completed first\" >&2; "
        "echo \"{\\\"installed\\\": true, \\\"app_home\\\": \\\"/somewhere/HologramChat.app\\\", "
        "\\\"build\\\": {\\\"version\\\": \\\"0.1.0\\\"}, "
        "\\\"url_handler\\\": {\\\"registered\\\": true}}\"; exit 0' TERM\n" + _BUSY))
    seen: list[str] = []
    out = client.install(seen.append, timeout=1, stop_grace=20)
    assert out["ok"] is True, out
    assert out["report"]["installed"] is True
    assert "/somewhere/HologramChat.app 0.1.0" in out["detail"]
    assert "the replacement was completed" in out["detail"]
    assert "kept" not in out["detail"]
    assert any("the replacement was completed first" in line for line in seen)


def test_a_timeout_that_interrupts_the_build_quotes_the_installers_own_outcome(tmp_path):
    client = _timeout_launcher(tmp_path, (
        "trap 'kill $busy; echo \"heads: install interrupted by SIGTERM; nothing was changed "
        "(the previous app, if any, is still in place)\" >&2; exit 1' TERM\n" + _BUSY))
    out = client.install(lambda line: None, timeout=1, stop_grace=20)
    assert out["ok"] is False
    assert out["detail"] == ("timed out after 1s and was stopped: install interrupted by SIGTERM; "
                             "nothing was changed (the previous app, if any, is still in place)")


def test_a_timeout_whose_installer_will_not_stop_claims_nothing_about_the_app(tmp_path):
    # SIGTERM ignored (inherited across exec): only the kill ends it.
    client = _timeout_launcher(tmp_path, "trap '' TERM\nexec sleep 60")
    out = client.install(lambda line: None, timeout=1, stop_grace=1)
    assert out["ok"] is False
    assert "was killed" in out["detail"] and "unknown" in out["detail"]
    assert "kept" not in out["detail"] and "nothing was changed" not in out["detail"]
    assert "bin/heads status" in out["detail"]


def test_a_timeout_never_turns_a_failed_exit_into_success(tmp_path):
    """Exit 0 alone is not enough: the report must say `installed`."""
    client = _timeout_launcher(tmp_path, "trap 'kill $busy; echo \"{}\"; exit 0' TERM\n" + _BUSY)
    out = client.install(lambda line: None, timeout=1, stop_grace=20)
    assert out["ok"] is False
    assert out["detail"].startswith("timed out after 1s and was stopped: ")
