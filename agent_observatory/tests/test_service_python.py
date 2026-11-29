"""service_python picks the installer-built component venv before the test runner's python,
and refuses an interpreter that cannot import what a service needs at startup (2026-11-12)."""
from __future__ import annotations

import os
import sys

import pytest

import service_python as sp


def _fake_venv(component_dir):
    """A component venv whose python is this interpreter under another path."""
    target = sp.venv_python(component_dir)
    target.parent.mkdir(parents=True)
    try:
        os.symlink(sys.executable, target)
    except (OSError, NotImplementedError):
        pytest.skip("cannot symlink an interpreter here")
    return target


def test_the_component_venv_wins_over_the_test_python(tmp_path):
    venv = _fake_venv(tmp_path)
    assert sp.service_python(tmp_path, probe="pass") == str(venv)


def test_without_a_venv_the_test_python_is_the_fallback(tmp_path):
    assert sp.service_python(tmp_path, probe="pass") == sys.executable


def test_a_python_that_cannot_serve_is_refused_even_when_it_is_the_venv(tmp_path):
    _fake_venv(tmp_path)
    assert sp.service_python(tmp_path, probe="import a_module_that_does_not_exist_x9") is None


def test_the_default_probe_loads_uvicorns_websocket_protocol():
    # Plain `import uvicorn` passed on 2026-11-11 while uvicorn could not start: the
    # websockets protocol is only imported when the server boots.
    assert "uvicorn.protocols.websockets.auto" in sp.SERVICE_PROBE
