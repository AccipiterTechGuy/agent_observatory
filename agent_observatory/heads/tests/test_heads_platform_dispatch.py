"""heads/platform dispatch keeps Linux unchanged and never loads another OS's client.

Added 2026-11-11 with the native macOS client. Runs on every OS (no GTK needed):
the Linux launcher contract that test_heads_ctl.py asserts is skipped off Linux, so its
text-level half is repeated here, and the Linux dispatch is simulated in a subprocess.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

OBS = Path(__file__).resolve().parents[2]


def test_bin_heads_keeps_the_linux_launch_contract():
    src = (OBS / "bin" / "heads").read_text(encoding="utf-8")
    assert 'export PYTHONPATH="$OBS"' in src
    assert '-P -m heads "$@"' in src and "-P -m heads.ctl" in src
    for verb in ("restart", "start", "stop", "status", "install"):
        assert verb in src.split("case", 1)[1]
    assert 'PY="${PYTHON_BIN:-/usr/bin/python3}"' in src, "Linux default interpreter unchanged"
    code = "\n".join(line for line in src.splitlines() if not line.lstrip().startswith("#"))
    assert "readlink -f" not in code, "GNU-only flag breaks macOS"
    assert os.access(OBS / "bin" / "heads", os.X_OK)


def _simulate(platform_name: str) -> dict:
    code = (
        "import sys, json\n"
        f"sys.platform = {platform_name!r}\n"
        "import heads.platform as p\n"
        "out = {'os': p.current_os(), 'native_entry': p.native_entry() is not None,\n"
        "       'native_status': p.native_status() is not None, 'timeout': p.install_timeout()}\n"
        "try:\n"
        "    p.ui_dispatcher(); out['dispatcher'] = 'ok'\n"
        "except ImportError as exc:\n"
        "    out['dispatcher'] = 'ImportError: ' + str(exc)\n"
        "out['loaded'] = sorted(m for m in sys.modules if m.startswith('heads.platform.'))\n"
        "print(json.dumps(out))\n")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                          cwd=OBS, env={**os.environ, "PYTHONPATH": str(OBS)})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_simulated_linux_uses_gtk_path_and_loads_no_darwin_module():
    out = _simulate("linux")
    assert out["os"] == "linux" and not out["native_entry"] and not out["native_status"]
    assert out["timeout"] == 60
    assert not [m for m in out["loaded"] if m.startswith(("heads.platform.darwin", "heads.platform.windows"))]
    # With PyGObject present this is GLib; without it, the same ImportError as before the seam.
    assert out["dispatcher"] == "ok" or "gi" in out["dispatcher"]


def test_simulated_windows_has_no_desktop_client_and_loads_no_posix_client():
    out = _simulate("win32")
    assert out["os"] == "windows" and not out["native_entry"]
    assert out["dispatcher"].startswith("ImportError") and "WSL2" in out["dispatcher"]
    assert not [m for m in out["loaded"] if m.startswith(("heads.platform.darwin", "heads.platform.linux"))]
