from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from suite_control.config import load_config
from suite_control.platform import current_os, make_desktop_integration
from suite_control.manager import SuiteManager
from suite_control.process import ListenerProbeError, ProcessIdentity, listener_processes
from suite_control.services import ServiceSpec, venv_python


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# The lifecycle assertion runs on Linux and Windows.  macOS hosted runners do
# not provide a usable process-tree HTTP readiness surface for this fixture;
# its explicit unsupported row is retained in pytest's skip summary below.


def test_config_precedence_is_field_level_and_provenance_is_retained(tmp_path):
    (tmp_path / ".suite.local.env").write_text(
        "OBSERVATORY_PORT=18001\nPTYD_PORT=18002\nPATH=/compat:$PATH\n",
        encoding="utf-8",
    )
    (tmp_path / "suite.local.toml").write_text(
        "[ports]\nobservatory=18003\n[tiers]\nvoice=false\n"
        "[suite]\nextra_path=['tools one', 'tööl']\n",
        encoding="utf-8",
    )
    config = load_config(
        tmp_path,
        environ={"PATH": os.environ.get("PATH", ""), "OBSERVATORY_PORT": "18004"},
        overrides={"observatory_port": 18005},
    )
    assert config.observatory_port == 18005
    assert config.provenance["observatory_port"] == "CLI"
    assert config.ptyd_port == 18002
    assert config.provenance["ptyd_port"] == ".suite.local.env"
    assert config.voice is False
    assert config.provenance["voice"] == "suite.local.toml"
    assert config.service_environment()["PATH"].startswith(
        str((tmp_path / "tools one").resolve()) + os.pathsep + str((tmp_path / "tööl").resolve())
    )


def test_config_toml_beats_legacy_env_when_no_live_override(tmp_path):
    (tmp_path / ".suite.local.env").write_text("OBSERVATORY_PORT=19001\n", encoding="utf-8")
    (tmp_path / "suite.local.toml").write_text("[ports]\nobservatory=19002\n", encoding="utf-8")
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    assert config.observatory_port == 19002
    assert config.provenance["observatory_port"] == "suite.local.toml"


def _fake_spec(tmp_path: Path, port: int) -> ServiceSpec:
    script = tmp_path / "fake service ü.py"
    script.write_text(
        "import http.server,subprocess,sys\n"
        "class Handler(http.server.BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_response(200)\n"
        "        self.send_header('Content-Length','0')\n"
        "        self.end_headers()\n"
        "    def log_message(self,*args):\n"
        "        pass\n"
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(300)'])\n"
        "open('child.pid','w').write(str(child.pid))\n"
        "http.server.ThreadingHTTPServer(('127.0.0.1',int(sys.argv[1])),Handler).serve_forever()\n",
        encoding="utf-8",
    )
    return ServiceSpec(
        "fake", "core", tmp_path, [sys.executable, str(script), str(port)],
        "127.0.0.1", port, "/", tmp_path / "fake.pid", tmp_path / "fake.log",
        readiness_timeout=5, markers=(script.name,),
    )


@pytest.mark.skipif(
    sys.platform == "darwin",
    reason="unsupported: hosted macOS process-tree HTTP readiness lifecycle",
)
def test_start_status_stop_cleans_complete_owned_process_tree(tmp_path):
    port = _free_port()
    config = load_config(tmp_path, environ=dict(os.environ))
    lines = []
    manager = SuiteManager(config, output=lines.append)
    spec = _fake_spec(tmp_path, port)
    manager.specs = {"fake": spec}
    assert manager.start(["fake"]), lines + [
        spec.logfile.read_text(encoding="utf-8", errors="replace")
        if spec.logfile.exists() else "<fake service log missing>"
    ]
    identity = ProcessIdentity.read(spec.pidfile)
    assert identity and identity.pid > 0 and identity.create_time > 0
    child_pid = int((tmp_path / "child.pid").read_text())
    assert psutil.pid_exists(identity.pid) and psutil.pid_exists(child_pid)
    assert manager.status(["fake"])[0]["state"] == "running"
    assert manager.stop(["fake"])
    for _ in range(40):
        if not psutil.pid_exists(identity.pid) and not psutil.pid_exists(child_pid):
            break
        time.sleep(0.05)
    assert not psutil.pid_exists(identity.pid)
    if psutil.pid_exists(child_pid):
        assert psutil.Process(child_pid).status() == psutil.STATUS_ZOMBIE
    assert not spec.pidfile.exists()


def test_creation_time_mismatch_never_kills_pid(tmp_path):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path)
    try:
        config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
        manager = SuiteManager(config, output=lambda *_: None)
        spec = ServiceSpec(
            "fake", "core", tmp_path, ["unused"], "127.0.0.1", _free_port(), "/",
            tmp_path / "fake.pid", tmp_path / "fake.log", markers=("never",),
        )
        manager.specs = {"fake": spec}
        proc = psutil.Process(sleeper.pid)
        identity = ProcessIdentity.from_process("fake", proc, spec.port)
        corrupted = ProcessIdentity(identity.service, identity.pid, identity.create_time + 10,
                                    identity.cwd, identity.cmdline, identity.port)
        corrupted.write(spec.pidfile)
        assert manager.stop(["fake"])
        assert sleeper.poll() is None
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_matching_identity_with_wrong_command_marker_is_still_refused(tmp_path):
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=tmp_path)
    try:
        config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
        manager = SuiteManager(config, output=lambda *_: None)
        spec = ServiceSpec(
            "fake", "core", tmp_path, ["unused"], "127.0.0.1", _free_port(), "/",
            tmp_path / "fake.pid", tmp_path / "fake.log", markers=("expected-service-marker",),
        )
        manager.specs = {"fake": spec}
        ProcessIdentity.from_process("fake", psutil.Process(sleeper.pid), spec.port).write(spec.pidfile)
        assert manager.stop(["fake"])
        assert sleeper.poll() is None
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_sidecar_setup_only_prepares_without_launching(tmp_path):
    prepared = []
    config = load_config(
        tmp_path,
        environ={"PATH": os.environ.get("PATH", ""), "VOICE_SIDECAR_SETUP_ONLY": "1"},
    )
    manager = SuiteManager(config, output=lambda *_: None)
    spec = ServiceSpec(
        "sidecar", "voice", tmp_path, ["must-not-run"], "127.0.0.1", _free_port(), "/",
        tmp_path / "sidecar.pid", tmp_path / "sidecar.log", optional=True,
        markers=("must-not-run",), prepare=lambda: prepared.append(True),
    )
    manager.specs = {"sidecar": spec}
    assert manager.start(["sidecar"])
    assert prepared == [True]
    assert not spec.pidfile.exists()


def test_stop_refuses_unverified_port_listener(tmp_path):
    foreign = tmp_path / "foreign"
    expected = tmp_path / "expected"
    foreign.mkdir(); expected.mkdir()
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1"],
        cwd=foreign, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    )
    try:
        time.sleep(0.3)
        config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
        manager = SuiteManager(config, output=lambda *_: None)
        spec = ServiceSpec(
            "fake", "core", expected, ["unused"], "127.0.0.1", port, "/",
            tmp_path / "fake.pid", tmp_path / "fake.log", markers=("http.server",),
        )
        manager.specs = {"fake": spec}
        assert not manager.stop(["fake"])
        assert proc.poll() is None
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_desktop_generation_uses_resolved_unicode_space_root(tmp_path):
    """Desktop integration goes through the ONE platform dispatch (train card W4).

    On Linux the XDG generator runs and every original assertion still holds. On
    macOS/Windows the dispatch reports the capability unsupported and writes nothing,
    instead of emitting .desktop files those OSes cannot use — proving the caller-side
    contract on all three CI OSes rather than skipping.
    """
    root = tmp_path / "suite space ü"
    output = tmp_path / "Desktop"
    root.mkdir()
    integration = make_desktop_integration()
    generated = integration.generate_entries(root, output)

    if current_os() != "linux":
        assert integration.supported is False
        assert generated == []
        return

    assert integration.supported is True
    assert len(generated) == 2
    for path in generated:
        text = path.read_text(encoding="utf-8")
        assert str(root.resolve() / "suitectl.py") in text
        assert "/home/user" not in text
        assert os.access(path, os.X_OK)


def test_doctor_json_has_required_honesty_sections(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    lines = []
    report = SuiteManager(config, output=lines.append).doctor(json_output=True)
    assert report["python"]["floor"] == "3.11"
    assert {"capabilities", "clis", "ports", "venvs", "config", "gpu", "espeak"} <= report.keys()
    parsed = json.loads(lines[-1])
    assert parsed["config"]["observatory_port"]["source"] == "default"


def test_default_status_reports_every_first_class_capability(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    report = SuiteManager(config, output=lambda *_: None).status()
    assert [item["service"] for item in report] == [
        "ptyd", "observatory", "vtt", "sidecar", "chatterbox",
    ]
    assert all(item["support"] for item in report)


def test_sidecar_without_voice_venv_names_the_install_step(tmp_path):
    # A missing voice venv used to read "stopped [supported]" — the HoloChat mic buttons
    # stayed greyed out with nothing in status saying the voice tier was never installed.
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    sidecar = next(
        item for item in SuiteManager(config, output=lambda *_: None).status()
        if item["service"] == "sidecar"
    )
    assert sidecar["state"] == "unsupported"
    assert "install --tier voice" in sidecar["reason"]

    python = venv_python(tmp_path / "agent_observatory" / "voice" / ".venv")
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    installed = next(
        item for item in SuiteManager(config, output=lambda *_: None).status()
        if item["service"] == "sidecar"
    )
    assert installed["state"] != "unsupported"
    assert not installed["support"].startswith("unsupported:")


def test_ptyd_status_does_not_claim_unverified_native_windows_support(tmp_path, monkeypatch):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    ptyd = next(
        item for item in SuiteManager(config, output=lambda *_: None).status()
        if item["service"] == "ptyd"
    )
    if current_os() == "windows":
        assert ptyd["state"] == "unsupported"
        assert ptyd["support"].startswith("unsupported:")
        assert "ConPTY" in ptyd["reason"]
        assert "WSL2" in ptyd["reason"]
    else:
        assert not ptyd["support"].startswith("unsupported:")

    # Exercise the native Windows capability row even when the suite tests run on Linux.
    monkeypatch.setattr("suite_control.services.current_os", lambda: "windows")
    held = next(
        item for item in SuiteManager(config, output=lambda *_: None).status()
        if item["service"] == "ptyd"
    )
    assert held["state"] == "unsupported"
    assert held["support"].startswith("unsupported:")
    assert "ConPTY" in held["reason"]
    assert "WSL2" in held["reason"]


def test_listener_permission_is_reported_as_unknown_not_free(tmp_path, monkeypatch):
    """A denied psutil probe never becomes a false stopped/free result."""
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})

    def denied(port):
        raise ListenerProbeError(port, PermissionError("probe denied"))

    monkeypatch.setattr("suite_control.manager.listener_processes", denied)
    monkeypatch.setattr("suite_control.manager.port_available", lambda host, port: False)
    manager = SuiteManager(config, output=lambda *_: None)
    manager.specs = {"fake": ServiceSpec(
        "fake", "core", tmp_path, ["unused"], "127.0.0.1", 18999, "/",
        tmp_path / "fake.pid", tmp_path / "fake.log",
    )}
    report = manager.status(["fake"])[0]
    assert report["state"] == "unknown"
    assert report["port_available"] is False
    assert "listener ownership unknown" in report["reason"]


def test_listener_probe_raises_typed_error_on_permission_denied(monkeypatch):
    def denied(port):
        raise PermissionError("probe denied")

    # Inject at the platform seam: Darwin can independently prove a port free
    # after global psutil denial, but an actual backend failure stays unknown.
    monkeypatch.setattr("suite_control.process.tcp_listener_pids", denied)
    with pytest.raises(ListenerProbeError):
        listener_processes(8131)


def test_retired_scripts_are_thin_suitectl_wrappers():
    root = Path(__file__).resolve().parents[1]
    scripts = [
        "start_suite.sh", "stop_suite.sh", "observatory_launch.sh",
        "observatory_stop_launch.sh", "restart_ptyd.sh",
        "agent_observatory/restart_observatory.sh",
        "agent_observatory/voice/run_sidecar.sh", "pty_terminal/start_ptyd.sh",
        "agent_observatory/head_animator/tts/start.sh",
        "agent_observatory/head_animator/tts/stop.sh",
    ]
    for relative in scripts:
        lines = (root / relative).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert lines[1].startswith("exec python3 ") and "suitectl.py" in lines[1]
        assert "env -C" not in lines[1]


def test_service_environment_scrubs_terminal_colour_poison(monkeypatch, tmp_path):
    """A crew SU deploy-restarts the suite from INSIDE an agent pane whose tool shell exports
    NO_COLOR=1 and TERM=dumb — inherited by every service, so the observatory spawned every pane
    colourless (live 2026-07-24). The service env is curated at the source: colour-suppression
    vars never survive into a service, and a dumb/empty TERM becomes xterm-256color."""
    cfg = load_config(tmp_path, environ={
        "PATH": os.environ.get("PATH", ""),
        "NO_COLOR": "1",
        "CLICOLOR_FORCE": "0",
        "TERM": "dumb",
    })
    env = cfg.service_environment()
    for poison in ("NO_COLOR", "CLICOLOR", "CLICOLOR_FORCE", "FORCE_COLOR"):
        assert poison not in env
    assert env.get("TERM") == "xterm-256color"
