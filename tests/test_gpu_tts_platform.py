"""P3 Chatterbox migration: repo venv default, offline runtime, honest devices, Rhubarb.

platform_support.py is deliberately torch-free so every device/offline/rhubarb branch
runs here with mocked backends — no GPU stack in this venv, exactly as the card demands
(mps is expected-ok-untested until P5, so it is proven by mock, never claimed proven).
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from suite_control.config import load_config
from suite_control.install import component_table
from suite_control.manager import SuiteManager
from suite_control.services import chatterbox_launch_env, chatterbox_venv, service_specs

ROOT = Path(__file__).resolve().parents[1]
TTS = ROOT / "agent_observatory" / "head_animator" / "tts"


def _load_platform_support():
    spec = importlib.util.spec_from_file_location("tts_platform_support",
                                                  TTS / "platform_support.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ps = _load_platform_support()


def _torch(cuda: bool = False, mps: bool | None = None):
    """A stand-in torch module: only the probes pick_device actually asks for."""
    backends = SimpleNamespace()
    if mps is not None:
        backends.mps = SimpleNamespace(is_available=lambda: mps)
    return SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: cuda),
                           backends=backends)


# ------------------------------------------------------------- device selection (#17)


def test_device_cuda_wins_on_any_platform():
    assert ps.pick_device(_torch(cuda=True, mps=True), system="Linux") == ("cuda", None)
    assert ps.pick_device(_torch(cuda=True, mps=True), system="Darwin") == ("cuda", None)


def test_device_mps_claimed_only_on_macos_and_exports_fallback(monkeypatch):
    monkeypatch.delenv("PYTORCH_ENABLE_MPS_FALLBACK", raising=False)
    device, warning = ps.pick_device(_torch(cuda=False, mps=True), system="Darwin")
    assert device == "mps" and warning is None
    # Unsupported ops must fall back to CPU instead of crashing (card §4).
    assert os.environ["PYTORCH_ENABLE_MPS_FALLBACK"] == "1"


def test_device_mps_available_on_non_macos_is_never_claimed():
    # A backend that *reports* available off-macOS is not an honest mps claim.
    device, warning = ps.pick_device(_torch(cuda=False, mps=True), system="Linux")
    assert device == "cpu"
    assert warning and "real time" in warning


def test_device_cpu_branch_warns_about_rtf():
    device, warning = ps.pick_device(_torch(cuda=False, mps=False), system="Darwin")
    assert device == "cpu"
    assert warning and "slower than real time" in warning


def test_device_cpu_when_torch_has_no_mps_backend_at_all():
    device, _ = ps.pick_device(_torch(cuda=False, mps=None), system="Darwin")
    assert device == "cpu"


# --------------------------------------------------------------- offline runtime (§3)


def test_runtime_offline_reflects_hf_hub_offline():
    assert ps.runtime_offline({"HF_HUB_OFFLINE": "1"}) is True
    assert ps.runtime_offline({}) is False


def test_chatterbox_online_is_the_documented_escape_hatch():
    assert ps.runtime_offline({"HF_HUB_OFFLINE": "1", "CHATTERBOX_ONLINE": "1"}) is False


def test_offline_load_error_names_the_fix_and_the_hatch():
    error = ps.offline_load_error("turbo", OSError("no snapshot"))
    assert isinstance(error, ps.OfflineCacheMissError)
    text = str(error)
    assert "install --tier gpu-tts" in text
    assert "CHATTERBOX_ONLINE" in text
    assert "no snapshot" in text            # the underlying cause is never hidden


def test_launch_env_default_stays_offline_and_online_hatch_lifts_it(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    base = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    kept = chatterbox_launch_env(config, dict(base), system="Linux")
    assert kept["HF_HUB_OFFLINE"] == "1" and kept["TRANSFORMERS_OFFLINE"] == "1"
    lifted = chatterbox_launch_env(config, {**base, "CHATTERBOX_ONLINE": "1"}, system="Linux")
    assert "HF_HUB_OFFLINE" not in lifted and "TRANSFORMERS_OFFLINE" not in lifted


def test_launch_env_exports_mps_fallback_only_on_macos(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    darwin = chatterbox_launch_env(config, {}, system="Darwin")
    assert darwin["PYTORCH_ENABLE_MPS_FALLBACK"] == "1"
    linux = chatterbox_launch_env(config, {}, system="Linux")
    assert "PYTORCH_ENABLE_MPS_FALLBACK" not in linux


def test_service_environment_spawns_chatterbox_offline_at_the_repo_cache(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    env = config.service_environment()
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["HF_HOME"] == str(config.hf_cache)


def test_hostile_inherited_env_cannot_defeat_the_offline_repo_cache(tmp_path):
    """Auditor finding 1 (rework #1): the REAL spawn-env composition — an inherited
    environment pointing at a foreign cache with offline explicitly disabled — must
    still spawn chatterbox on THIS repo's cache, offline."""
    hostile = {"PATH": os.environ.get("PATH", ""),
               "HF_HOME": "/tmp/foreign-hf", "HF_HUB_CACHE": "/tmp/foreign-hub",
               "HF_HUB_OFFLINE": "0", "TRANSFORMERS_OFFLINE": "0"}
    config = load_config(tmp_path, environ=hostile)
    env = chatterbox_launch_env(config, config.service_environment(), system="Linux")
    assert env["HF_HOME"] == str(config.hf_cache)
    assert env["HF_HUB_CACHE"] == str(config.hf_cache / "hub")
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"


def test_online_hatch_under_hostile_env_lifts_offline_but_keeps_the_repo_cache(tmp_path):
    """CHATTERBOX_ONLINE=1 re-enables downloads ONLY — the cache layout is a contract:
    an online fetch still lands in the repo cache the installer owns, never a foreign one."""
    hostile = {"PATH": os.environ.get("PATH", ""),
               "HF_HOME": "/tmp/foreign-hf", "HF_HUB_OFFLINE": "0",
               "CHATTERBOX_ONLINE": "1"}
    config = load_config(tmp_path, environ=hostile)
    env = chatterbox_launch_env(config, config.service_environment(), system="Linux")
    assert env["HF_HOME"] == str(config.hf_cache)
    assert env["HF_HUB_CACHE"] == str(config.hf_cache / "hub")
    assert "HF_HUB_OFFLINE" not in env and "TRANSFORMERS_OFFLINE" not in env


# ------------------------------------------------------------- venv migration (#15)


def test_chatterbox_venv_default_is_repo_contained(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    assert chatterbox_venv(config) == tmp_path / "agent_observatory" / "head_animator" / "tts" / ".venv"


def test_chatterbox_venv_env_override_still_wins(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", ""),
                                            "CHATTERBOX_VENV": str(tmp_path / "elsewhere")})
    assert chatterbox_venv(config) == tmp_path / "elsewhere"


def test_launcher_and_installer_agree_on_the_venv(tmp_path):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    spec = service_specs(config)["chatterbox"]
    comp = component_table(config)["gpu-tts"]
    expected = tmp_path / "agent_observatory" / "head_animator" / "tts" / ".venv"
    assert comp.venv == expected
    assert spec.argv[0] == str(expected / ("Scripts/python.exe" if os.name == "nt" else "bin/python"))
    # missing env routes the operator at the installer, not at a path error
    assert "install --tier gpu-tts" in spec.unsupported_reason
    # the runtime env is verified with the REAL runtime imports at start
    assert set(comp.imports) >= {"torch", "chatterbox", "soundfile"}


def test_new_venv_is_gitignored():
    import subprocess
    # probe a file INSIDE the venv: the dir-only `.venv/` pattern cannot match a
    # bare nonexistent path, but everything under the dir is decidable lexically
    probe = ROOT / "agent_observatory" / "head_animator" / "tts" / ".venv" / "bin" / "python"
    result = subprocess.run(["git", "check-ignore", str(probe)], cwd=ROOT,
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, ".venv under head_animator/tts must be gitignored"


def test_doctor_reports_chatterbox_venv_and_orphaned_legacy(tmp_path, monkeypatch):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    new_python = tmp_path / "agent_observatory" / "head_animator" / "tts" / ".venv" / "bin" / "python"
    new_python.parent.mkdir(parents=True)
    new_python.write_text("")
    legacy = tmp_path / "fake-home-venvs" / "chatterbox-tts"
    legacy.mkdir(parents=True)
    monkeypatch.setattr("suite_control.manager.LEGACY_CHATTERBOX_VENV", legacy)
    report = SuiteManager(config, output=lambda *_: None).doctor(json_output=True)
    venvs = report["venvs"]
    assert "chatterbox" in venvs
    assert venvs["chatterbox-legacy"]["path"] == str(legacy)
    assert "orphaned-legacy" in venvs["chatterbox-legacy"]["state"]


def test_doctor_stays_quiet_when_legacy_env_is_gone(tmp_path, monkeypatch):
    config = load_config(tmp_path, environ={"PATH": os.environ.get("PATH", "")})
    monkeypatch.setattr("suite_control.manager.LEGACY_CHATTERBOX_VENV",
                        tmp_path / "no-such-dir")
    report = SuiteManager(config, output=lambda *_: None).doctor(json_output=True)
    assert "chatterbox-legacy" not in report["venvs"]


# --------------------------------------------------------- requirements split (#15b)


def test_runtime_requirements_hold_no_eval_packages():
    runtime = (TTS / "requirements.txt").read_text(encoding="utf-8")
    for eval_only in ("faster-whisper", "jiwer", "Resemblyzer", "pytest"):
        assert eval_only not in runtime
    assert "setuptools<81" in runtime            # the REQUIRED watermarker ceiling
    assert "chatterbox-tts==" in runtime


def test_eval_requirements_are_a_separate_documented_opt_in():
    eval_text = (TTS / "requirements-eval.txt").read_text(encoding="utf-8")
    for package in ("faster-whisper==", "jiwer==", "Resemblyzer==", "pytest=="):
        assert package in eval_text
    assert "pip install" in eval_text            # the opt-in command is documented


# ----------------------------------------------------------------- rhubarb (#16)


def test_rhubarb_supported_on_linux_x86_64_points_into_repo_tools():
    path, reason = ps.rhubarb_lookup(environ={}, system="Linux", machine="x86_64")
    assert reason == ""
    assert path == ROOT / "tools" / "Rhubarb-Lip-Sync-1.14.0-Linux" / "rhubarb"


def test_rhubarb_amd64_alias_maps_to_x86_64():
    path, reason = ps.rhubarb_lookup(environ={}, system="Linux", machine="amd64")
    assert reason == "" and path is not None


@pytest.mark.parametrize("system,machine", [
    ("Darwin", "arm64"), ("Darwin", "x86_64"), ("Windows", "AMD64"), ("Linux", "aarch64"),
])
def test_rhubarb_unsupported_platforms_report_honestly(system, machine):
    path, reason = ps.rhubarb_lookup(environ={}, system=system, machine=machine)
    assert path is None
    assert f"unsupported on {system.lower()}" in reason
    assert "degrades gracefully" in reason


def test_rhubarb_bin_override_beats_platform_policy():
    path, reason = ps.rhubarb_lookup(environ={"RHUBARB_BIN": "/opt/custom/rhubarb"},
                                     system="Windows", machine="AMD64")
    assert path == Path("/opt/custom/rhubarb") and reason == ""


def test_rhubarb_tools_dir_override_is_honored():
    path, _ = ps.rhubarb_lookup(environ={"TOOLS_DIR": "/srv/tools"},
                                system="Linux", machine="x86_64")
    assert path == Path("/srv/tools") / "Rhubarb-Lip-Sync-1.14.0-Linux" / "rhubarb"


# ------------------------------------------- device failures are not cache misses (2026-10-30)
def test_cuda_out_of_memory_is_a_device_error_not_a_missing_weights_error():
    """Live 2026-10-30: the router's model held 21 GB of a 24 GB GPU; Chatterbox's CUDA OOM
    was reported as 'the weights are missing or incomplete — run install'."""
    class OutOfMemoryError(RuntimeError):
        pass
    oom = OutOfMemoryError("CUDA out of memory. Tried to allocate 16.00 MiB.")
    assert ps.is_device_error(oom)
    assert ps.is_device_error(RuntimeError("CUDA error: an illegal memory access"))
    assert not ps.is_device_error(FileNotFoundError("model.safetensors not found"))
    msg = str(ps.device_load_error("original", "cuda", oom))
    assert "installed" in msg and "CUDA_VISIBLE_DEVICES=" in msg
    assert "missing" not in msg and "install --tier" not in msg


def test_server_maps_device_errors_before_the_offline_cache_message():
    src = (TTS / "server.py").read_text(encoding="utf-8")
    body = src[src.index("def load_model"):src.index("_models[name] = model")]
    assert body.index("is_device_error(exc)") < body.index("runtime_offline()")
    life = src[src.index("async def lifespan"):]
    assert "except DeviceLoadError" in life.split("except Exception")[0], \
        "a device failure at preload must abort startup, not leave a 'healthy' server"
