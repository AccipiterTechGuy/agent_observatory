"""P2a — GET /api/voice/status (read-only dep probe) + installer config + badge.

voice_status.py must be strictly read-only (it lives under observatory/ and is re-scanned by
the startup self-check), detect tools without subprocess/shutil, and feed the hidden installer
badge with per-OS install presets the browser can echo back to the gated open_paste.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os

import pytest

import app
from observatory import voice_status as vs
from observatory import actions
from route_introspect import route_paths


# --------------------------------------------------------------- read-only invariant
def test_voice_status_module_is_read_only():
    p = app._PKG_ROOT / "observatory" / "voice_status.py"
    offences = app._scan_ast_for_mutation(p, p.read_text(encoding="utf-8"))
    assert offences == [], "voice_status.py must be read-only: " + "; ".join(offences)


def test_voice_status_no_subprocess_no_shutil():
    # AST-level (robust to the docstring mentioning the words): neither may be IMPORTED,
    # so neither can be called — the no-subprocess / no-shutil-which constraint.
    tree = ast.parse((app._PKG_ROOT / "observatory" / "voice_status.py").read_text(encoding="utf-8"))
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported.update(a.name.split(".")[0] for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            imported.add(n.module.split(".")[0])
    assert "subprocess" not in imported and "shutil" not in imported


# --------------------------------------------------------------- detection primitives
def test_which_is_a_path_scan(monkeypatch, tmp_path):
    b = tmp_path / "fakebin"; b.write_text("#!/bin/sh\n", encoding="utf-8"); b.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.delenv("PATHEXT", raising=False)          # Linux/macOS: the bare name only
    assert vs._which("fakebin") is True
    assert vs._which("definitely-not-here") is False


def test_which_honours_pathext_like_shutil_which(monkeypatch, tmp_path):
    """With ``%PATHEXT%`` set (Windows always sets it) a bare name is tried with each extension
    and NEVER bare — an extensionless file is not a program there, though it passes X_OK."""
    (tmp_path / "fakebin").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "fakebin").chmod(0o755)
    (tmp_path / "ffmpeg.EXE").write_bytes(b"MZ")
    (tmp_path / "ffmpeg.EXE").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("PATHEXT", os.pathsep.join([".COM", ".EXE", ".BAT", ".CMD"]))
    assert vs._which("ffmpeg") is True
    assert vs._which("ffmpeg.EXE") is True               # already carries an extension
    assert vs._which("fakebin") is False


def test_http_ok(monkeypatch):
    class _R:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(vs.urllib.request, "urlopen", lambda *a, **k: _R())
    assert vs._http_ok("http://x/health", 0.1) is True
    import urllib.error
    def _boom(*a, **k): raise urllib.error.URLError("refused")
    monkeypatch.setattr(vs.urllib.request, "urlopen", _boom)
    assert vs._http_ok("http://x/health", 0.1) is False


def test_detect_os_linuxmint(monkeypatch):
    monkeypatch.setattr(vs.platform, "system", lambda: "Linux")
    monkeypatch.setattr(vs, "_read_os_release", lambda: {"ID": "linuxmint", "ID_LIKE": "ubuntu debian"})
    assert vs._detect_os() == ("linuxmint", "apt")
    monkeypatch.setattr(vs, "_read_os_release", lambda: {"ID": "weirdistro", "ID_LIKE": "debian"})
    assert vs._detect_os()[1] == "apt"   # unknown ID -> ID_LIKE family


# --------------------------------------------------------------- status assembly
def _status(monkeypatch, *, ffmpeg, vtt, stt):
    monkeypatch.setattr(vs, "_which", lambda b: ffmpeg)
    monkeypatch.setattr(vs, "_http_ok", lambda url, t=0.4: (vtt if "8177" in url else stt))
    monkeypatch.setattr(vs, "_detect_os", lambda: ("linuxmint", "apt"))
    return asyncio.run(vs.voice_status())


def test_ready_when_required_present(monkeypatch):
    d = _status(monkeypatch, ffmpeg=True, vtt=True, stt=True)
    assert d["ready"] is True and d["missing"] == []


def test_missing_stt_carries_install_preset(monkeypatch):
    d = _status(monkeypatch, ffmpeg=True, vtt=True, stt=False)
    assert d["ready"] is False and d["missing"] == ["stt"]
    stt = next(t for t in d["tools"] if t["key"] == "stt")
    assert stt["present"] is False and stt["install"]["preset"] == "make_sidecar_venv"
    assert stt["install"]["cmd"] == actions._PASTE_PRESETS["make_sidecar_venv"]
    assert str(app._PKG_ROOT / "voice" / ".venv") in stt["install"]["cmd"]


def test_missing_stt_setup_command_targets_this_checkout(monkeypatch):
    # The guard's intent: the install cmd derives from THIS module's location at CALL time, never
    # a baked-in literal. Asserting the literal main-tree path is ABSENT can't work in the main
    # checkout (there _PKG_ROOT/voice IS that path), so prove derivation directly instead:
    # (1) _VOICE_DIR itself comes from the module file, (2) the cmd tracks _VOICE_DIR wherever
    # it points — a re-hardcoded literal in _sidecar_install_cmd would ignore the patch and fail.
    from pathlib import Path
    assert vs._VOICE_DIR == Path(vs.__file__).resolve().parent.parent / "voice"
    fake = Path("/nonexistent-checkout/agent_observatory/voice")
    monkeypatch.setattr(vs, "_VOICE_DIR", fake)
    d = _status(monkeypatch, ffmpeg=True, vtt=True, stt=False)
    stt = next(t for t in d["tools"] if t["key"] == "stt")
    cmd = stt["install"]["cmd"]
    assert str(fake) in cmd
    assert str(app._PKG_ROOT / "voice" / ".venv") not in cmd


def test_missing_vtt_carries_install_preset(monkeypatch):
    d = _status(monkeypatch, ffmpeg=True, vtt=False, stt=True)
    assert d["ready"] is False and d["missing"] == ["vtt"]
    vtt = next(t for t in d["tools"] if t["key"] == "vtt")
    assert vtt["present"] is False and vtt["install"]["preset"] == "start_vtt_service"
    assert vtt["install"]["cmd"] == actions._PASTE_PRESETS["start_vtt_service"]
    assert str(app._PKG_ROOT.parent / "video_transformation_to_text") in vtt["install"]["cmd"]


def test_missing_vtt_setup_command_targets_this_checkout(monkeypatch):
    # Sibling of the STT guard above — the VTT install command must target THIS checkout, not
    # the hardcoded main tree (the gap that let actions.py:597 hardcode ~/agent_observatory_v1).
    # Same derivation proof as the STT guard: no literal path can express this in the main tree.
    from pathlib import Path
    assert vs._VTT_DIR == Path(vs.__file__).resolve().parent.parent.parent / "video_transformation_to_text"
    fake = Path("/nonexistent-checkout/video_transformation_to_text")
    monkeypatch.setattr(vs, "_VTT_DIR", fake)
    d = _status(monkeypatch, ffmpeg=True, vtt=False, stt=True)
    vtt = next(t for t in d["tools"] if t["key"] == "vtt")
    cmd = vtt["install"]["cmd"]
    assert str(fake) in cmd
    assert str(app._PKG_ROOT.parent / "video_transformation_to_text") not in cmd


def test_ffmpeg_is_optional(monkeypatch):
    # ffmpeg absent must NOT block readiness (the VTT service bundles its own decoder)
    d = _status(monkeypatch, ffmpeg=False, vtt=True, stt=True)
    assert d["ready"] is True and "ffmpeg" not in d["missing"]
    ff = next(t for t in d["tools"] if t["key"] == "ffmpeg")
    assert ff["optional"] is True and ff["present"] is False


# --------------------------------------------------------------- endpoint + config + presets
def test_endpoint_registered_and_runs(monkeypatch):
    assert "/api/voice/status" in route_paths(app.app)
    monkeypatch.setattr(vs, "_which", lambda b: True)
    monkeypatch.setattr(vs, "_http_ok", lambda url, t=0.4: True)
    monkeypatch.setattr(vs, "_detect_os", lambda: ("linuxmint", "apt"))
    # The handler moved out of app.py into api/voice.py (A7 architecture refactor);
    # call the module that OWNS the route now so this keeps exercising the real handler
    # (the route-set assertion above still proves it is mounted on the live app).
    import api.voice as voicemod
    assert json.loads(asyncio.run(voicemod.api_voice_status()).body)["ready"] is True


def test_installer_presets_added_and_unblocked():
    for k in ("install_ffmpeg_apt", "start_vtt_service", "make_sidecar_venv"):
        assert k in actions._PASTE_PRESETS, "missing installer preset " + k
    # every preset must pass the runtime block-token re-check (none carries a blocked token)
    for cmd in actions._PASTE_PRESETS.values():
        low = cmd.lower()
        assert not any(tok in low for tok in actions._PASTE_BLOCKED), "preset carries a blocked token: " + cmd


def test_voice_deps_json_valid():
    d = json.loads((app._PKG_ROOT / "install" / "voice_deps.json").read_text(encoding="utf-8"))
    assert {"ffmpeg", "vtt", "stt"} <= {t["key"] for t in d["tools"]}


# (The /talk voice badge — a browser-HologramChat frontend over /api/voice/status — retired on
# 2026-10-30 with that page; the API and its server contract above stay.)


# --------------------------------------------------------------- the Windows hints
def _windows_status(monkeypatch, *, vtt, stt):
    monkeypatch.setattr(vs, "_which", lambda b: True)
    monkeypatch.setattr(vs, "_http_ok", lambda url, t=0.4: (vtt if "8177" in url else stt))
    monkeypatch.setattr(vs, "_detect_os", lambda: ("windows", "winget"))
    return asyncio.run(vs.voice_status())


def test_windows_gets_suitectl_setup_hints_never_the_posix_presets(monkeypatch):
    """systemd, a ``bin/pip`` venv and ``bash run_sidecar.sh`` cannot run on Windows: there the
    hint is suitectl's own install + start pair for THIS checkout — copy-only, never a paste
    preset (``actions._PASTE_PRESETS`` are POSIX shell text)."""
    d = _windows_status(monkeypatch, vtt=False, stt=False)
    assert d["missing"] == ["vtt", "stt"]
    tools = {t["key"]: t for t in d["tools"]}
    suitectl = os.path.join(str(app._PKG_ROOT.parent), "suitectl.py")
    for key, tier, service in (("vtt", "voice-in", "vtt"), ("stt", "voice", "sidecar")):
        inst = tools[key]["install"]
        assert inst["preset"] is None and inst["copy_only"] is True
        assert inst["cmd"] == (f"python '{suitectl}' install --tier {tier}; "
                               f"if ($?) {{ python '{suitectl}' start {service} }}")
        for posix in ("systemctl", "bin/", "bash ", "<repo>", "python3", "&&"):
            assert posix not in inst["cmd"], (key, posix)


def test_windows_setup_hint_targets_this_checkout(monkeypatch, tmp_path):
    monkeypatch.setattr(vs, "_PKG_ROOT", tmp_path / "agent_observatory")
    d = _windows_status(monkeypatch, vtt=False, stt=True)
    vtt = next(t for t in d["tools"] if t["key"] == "vtt")
    assert os.path.join(str(tmp_path), "suitectl.py") in vtt["install"]["cmd"]


def test_windows_setup_hint_quotes_a_path_powershell_would_interpolate(monkeypatch, tmp_path):
    root = tmp_path / "it's $HOME"
    monkeypatch.setattr(vs, "_PKG_ROOT", root / "agent_observatory")
    cmd = vs._suitectl_setup_cmd("stt")
    quoted = "'" + os.path.join(str(root), "suitectl.py").replace("'", "''") + "'"
    assert cmd.count(quoted) == 2 and '"' not in cmd


#: A stand-in ``python`` for the hint's two calls: logs ``<verb> <args>`` (never the path) and
#: exits 1 for the verb named in STUB_FAIL — a real native exit code, so PowerShell's ``$?``
#: behaves exactly as it does after a failed ``python suitectl.py install``.
_PYTHON_STUB = (
    '@>>"%STUB_LOG%" echo %2 %3 %4\r\n'
    '@if /i "%2"=="%STUB_FAIL%" exit /b 1\r\n'
    "@exit /b 0\r\n")


@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
@pytest.mark.parametrize("key,install,start", [
    ("vtt", "install --tier voice-in", "start vtt"),
    ("stt", "install --tier voice", "start sidecar"),
])
@pytest.mark.parametrize("fail", ["", "install"])
def test_windows_setup_hint_runs_in_the_windows_shells(tmp_path, shell, key, install, start, fail):
    """The hint, run VERBATIM by the Windows shells against a stub ``python``: it parses (no
    ``&&`` — Windows PowerShell 5.1, the shell pane's, rejects it), calls install then start,
    and skips the start when the install failed."""
    import shutil
    import subprocess
    from observatory.platform import current_os
    if current_os() != "windows":
        pytest.skip("Windows PowerShell hint; the python.cmd stub needs cmd.exe")
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"{shell} is not installed")
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    (stub_dir / "python.cmd").write_bytes(_PYTHON_STUB.encode("ascii"))
    script = tmp_path / "hint.ps1"
    script.write_bytes(b"\xef\xbb\xbf" + vs._suitectl_setup_cmd(key).encode("utf-8"))
    log = tmp_path / "calls.log"
    env = {**os.environ, "PATH": str(stub_dir) + os.pathsep + os.environ["PATH"],
           "STUB_LOG": str(log), "STUB_FAIL": fail or "-none-"}
    r = subprocess.run([exe, "-NoLogo", "-NoProfile", "-NonInteractive",
                        "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    calls = [ln.strip() for ln in log.read_text(encoding="utf-8", errors="replace").splitlines()
             if ln.strip()] if log.exists() else []
    assert "ParserError" not in r.stderr + r.stdout, r.stderr
    assert calls == ([install] if fail else [install, start]), (r.stdout, r.stderr)


def test_suitectl_knows_the_tiers_and_services_the_windows_hint_names():
    """Each hint's ``--tier`` is the one suitectl's own service spec installs that service from
    (read as text: the observatory suite does not import the launcher package)."""
    specs = (app._PKG_ROOT.parent / "suite_control" / "services.py").read_text(encoding="utf-8")
    for tier, service in vs._SUITECTL_SETUP.values():
        assert f'"{service}", "{tier}",' in specs, (service, tier)
