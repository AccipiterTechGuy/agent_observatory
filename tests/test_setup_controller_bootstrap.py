"""setup.sh controller bootstrap refuses cleanly instead of leaving a half-made venv.

Added 2026-11-11 (macOS validation, MAC-024). POSIX-only; no network: the stub interpreter
reports psutil AND ensurepip as missing, so setup.sh must stop before creating anything.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell bootstrap")


def test_no_ensurepip_means_clear_refusal_and_no_controller_dir(tmp_path):
    work = tmp_path / "suite"
    work.mkdir()
    shutil.copy2(ROOT / "setup.sh", work / "setup.sh")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "python3"
    stub.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        if [ "$1" = "-c" ]; then
          case "$2" in *psutil*|*ensurepip*) exit 1 ;; esac
        fi
        exec {sys.executable} "$@"
        """))
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    done = subprocess.run(["bash", str(work / "setup.sh")], cwd=work, env=env,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 1
    assert "no ensurepip" in done.stderr and "python3-venv" in done.stderr
    assert not (work / ".suite-controller").exists()
