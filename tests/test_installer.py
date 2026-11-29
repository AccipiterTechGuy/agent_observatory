"""Transactional installer tests — the rollback/lock/corruption/refusal paths.

Every destructive path (dep-install failure, staged-smoke failure, post-promotion
failure, double-fault rollback, transient file-lock, checksum corruption, running-
service refusal, stale-env repair) is exercised with injected failures so the
acceptance gate is proven without real hardware or heavy downloads.
"""

from __future__ import annotations

import functools
import hashlib
import json
import http.server
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from suite_control.config import load_config
from suite_control.download import (DownloadError, OfflineError, download_file,
                                    sha256_file)
from suite_control.install import (Component, ComponentResult, EnvPromotion, Installer,
                                   RollbackError, _boot_recipe,
                                   _quarantine, _venv_relocated)
from suite_control.services import venv_python

NOW = "2026-07-16T00:00:00+0000"
_SUITECTL = Path(__file__).resolve().parents[1] / "suitectl.py"


def _installer(root: Path) -> Installer:
    config = load_config(root, environ={"PATH": os.environ.get("PATH", "")})
    return Installer(config, output=lambda *_: None)


def _component(root: Path, *, key="fake", tier="core", service=None, reqs="",
               imports=(), smoke=None, venv_name=".venv", optional=None,
               assets=None) -> Component:
    reqfile = root / f"{key}-requirements.txt"
    reqfile.write_text(reqs, encoding="utf-8")
    return Component(
        key, tier, service, root / venv_name, reqfile, imports,
        optional=(tier != "core") if optional is None else optional,
        smoke=smoke, assets=assets,
    )


# --------------------------------------------------------------------------- #
# download manager                                                            #
# --------------------------------------------------------------------------- #
class _Server:
    def __init__(self, directory: Path):
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.httpd.shutdown()
        self.httpd.server_close()

    def url(self, name: str) -> str:
        return f"http://127.0.0.1:{self.port}/{name}"


def test_download_reuses_valid_checksummed_cache_without_network(tmp_path):
    dest = tmp_path / "asset.bin"
    dest.write_bytes(b"cached-payload")
    digest = sha256_file(dest)
    # No server running: a checksum-valid cache must be reused without a fetch.
    result = download_file("http://127.0.0.1:1/never", dest, sha256=digest, retries=1)
    assert result == dest and dest.read_bytes() == b"cached-payload"


def test_download_fetches_and_verifies_checksum(tmp_path):
    served = tmp_path / "served"
    served.mkdir()
    (served / "model.bin").write_bytes(b"real-model-bytes")
    digest = sha256_file(served / "model.bin")
    with _Server(served) as server:
        dest = tmp_path / "out" / "model.bin"
        result = download_file(server.url("model.bin"), dest, sha256=digest)
        assert result.read_bytes() == b"real-model-bytes"


def test_download_detects_corruption_cleans_partial_and_fails(tmp_path):
    served = tmp_path / "served"
    served.mkdir()
    (served / "model.bin").write_bytes(b"real-model-bytes")
    with _Server(served) as server:
        dest = tmp_path / "model.bin"
        with pytest.raises(DownloadError, match="checksum mismatch|failed to download"):
            download_file(server.url("model.bin"), dest, sha256="0" * 64, retries=2, backoff=0.0)
        assert not dest.exists()
        assert not dest.with_name(dest.name + ".partial").exists()


def test_download_offline_without_cache_is_explicit(tmp_path):
    with pytest.raises(OfflineError, match="offline"):
        download_file("http://example/model.bin", tmp_path / "model.bin", offline=True)


# --------------------------------------------------------------------------- #
# transactional install / rollback                                            #
# --------------------------------------------------------------------------- #
def test_install_component_builds_and_records_manifest(tmp_path):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")  # empty pinned set, offline => no network
    result = installer.install_component(comp, offline=True, now=NOW)
    assert result.ok and result.action == "installed"
    assert venv_python(comp.venv).is_file()
    entry = installer.manifest.component("fake")
    assert entry and entry["venv_path"] == str(comp.venv)
    assert entry["requirements_fingerprint"] and entry["last_smoke"]["ok"] is True


def test_failed_dep_install_rolls_back_leaving_previous_env(tmp_path):
    installer = _installer(tmp_path)
    good = _component(tmp_path, reqs="")
    assert installer.install_component(good, offline=True, now=NOW).ok
    marker = good.venv / "PREVIOUS_ENV"
    marker.write_text("keep-me", encoding="utf-8")
    # A bogus pinned dep with --no-index (offline) fails fast; active env must survive.
    broken = _component(tmp_path, reqs="totally-not-a-real-pkg-xyz==9.9.9\n")
    result = installer.install_component(broken, offline=True, now=NOW)
    assert not result.ok and result.action == "failed"
    assert marker.read_text() == "keep-me"          # untouched previous env
    leftovers = list(tmp_path.glob("*.staging-*")) + list(tmp_path.glob("*.backup-*"))
    assert leftovers == []                            # staging cleaned, no backup left


def test_failed_staged_smoke_never_replaces_active_env(tmp_path):
    installer = _installer(tmp_path)
    good = _component(tmp_path, reqs="")
    assert installer.install_component(good, offline=True, now=NOW).ok
    (good.venv / "SENTINEL").write_text("v1", encoding="utf-8")

    def failing_smoke(_python):
        raise RuntimeError("staged service refused to boot")

    bad = _component(tmp_path, reqs="", smoke=failing_smoke)
    result = installer.install_component(bad, offline=True, now=NOW)
    assert not result.ok and "failed" in result.action
    assert (good.venv / "SENTINEL").read_text() == "v1"


def test_post_promotion_failure_restores_backup(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    good = _component(tmp_path, reqs="")
    assert installer.install_component(good, offline=True, now=NOW).ok
    (good.venv / "SENTINEL").write_text("original", encoding="utf-8")

    def boom(_comp):
        raise RuntimeError("promoted env failed final validation")

    monkeypatch.setattr(installer, "_verify_promoted", boom)
    again = _component(tmp_path, reqs="")
    result = installer.install_component(again, offline=True, now=NOW)
    assert not result.ok and "rolled back" in result.detail
    assert (good.venv / "SENTINEL").read_text() == "original"   # restored from backup
    assert not list(tmp_path.glob("*.backup-*"))


def test_interrupt_after_backup_move_restores_previous_env(tmp_path, monkeypatch):
    """Finding 1a: a KeyboardInterrupt right after active->backup must leave the
    PREVIOUS env restored to the active slot (product stays operational)."""
    active = tmp_path / ".venv"
    active.mkdir()
    (active / "SENTINEL").write_text("v1", encoding="utf-8")
    staging = tmp_path / ".venv.staging"
    staging.mkdir()
    (staging / "NEW").write_text("new", encoding="utf-8")
    backup = tmp_path / ".venv.backup"

    import suite_control.txn as mod      # B6: _move lives here; EnvPromotion resolves it here
    real_move = mod._move
    calls = {"n": 0}

    def flaky_move(src, dst):
        calls["n"] += 1
        real_move(src, dst)                 # perform the real move ...
        if calls["n"] == 1:
            raise KeyboardInterrupt()       # ... then interrupt, active now absent

    monkeypatch.setattr(mod, "_move", flaky_move)
    with pytest.raises(KeyboardInterrupt):
        EnvPromotion(active, staging, backup).run(lambda _a: None)
    assert active.exists() and (active / "SENTINEL").read_text() == "v1"   # prior version restored
    assert not staging.exists()                                           # incomplete new env cleaned


def test_promotion_double_fault_preserves_both_old_and_new(tmp_path, monkeypatch):
    """Finding 1b: on a post-promotion verify failure whose rollback move is locked,
    BOTH the old env and the new (failed) env must remain on disk — nothing deleted."""
    active = tmp_path / ".venv"
    active.mkdir()
    (active / "OLD").write_text("old", encoding="utf-8")
    staging = tmp_path / ".venv.staging"
    staging.mkdir()
    (staging / "NEW").write_text("new", encoding="utf-8")
    backup = tmp_path / ".venv.backup"

    import suite_control.txn as mod      # B6: _move lives here; EnvPromotion resolves it here
    real_move = mod._move
    calls = {"n": 0}

    def flaky_move(src, dst):
        calls["n"] += 1
        if calls["n"] >= 3:                 # moves 1&2 succeed; the rollback move (3) is locked
            raise OSError("simulated lock during rollback move")
        return real_move(src, dst)

    monkeypatch.setattr(mod, "_move", flaky_move)

    def failing_verify(_active):
        raise RuntimeError("promoted env failed final validation")

    with pytest.raises(RollbackError) as exc:
        EnvPromotion(active, staging, backup).run(failing_verify)
    assert exc.value.old_env.exists()      # previous env preserved (backup)
    assert exc.value.new_env.exists()      # failed new env preserved, not deleted
    # the new env content is intact somewhere on disk (proof nothing was destroyed)
    surviving = list(tmp_path.rglob("NEW"))
    assert surviving and surviving[0].read_text() == "new"


def test_transient_file_lock_is_retried(monkeypatch):
    import suite_control.install as mod
    attempts = {"n": 0}

    def flaky():
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise PermissionError("file locked by indexer")
        return "done"

    assert mod._retry_fs(flaky, attempts=5, delay=0.0) == "done"
    assert attempts["n"] == 3


# --------------------------------------------------------------------------- #
# running-service refusal                                                     #
# --------------------------------------------------------------------------- #
def test_refuses_to_mutate_a_running_services_env(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    # Build the env first with no bound service (real machine state must not leak in).
    good = _component(tmp_path, service=None, reqs="")
    assert installer.install_component(good, offline=True, now=NOW).ok
    (good.venv / "LIVE").write_text("in-use", encoding="utf-8")

    # Now the same venv is claimed by a service reported as running: mutation refused.
    live = _component(tmp_path, service="observatory", reqs="")
    spec = installer.manager.specs["observatory"]
    monkeypatch.setattr(installer.manager, "state",
                        lambda s: {"state": "running", "healthy": True} if s is spec else {"state": "stopped"})
    result = installer.install_component(live, offline=True, now=NOW)
    assert not result.ok and result.action == "refused"
    assert (good.venv / "LIVE").read_text() == "in-use"   # env untouched


# --------------------------------------------------------------------------- #
# stale-environment detection + transactional repair                          #
# --------------------------------------------------------------------------- #
def test_detect_stale_flags_relocated_venv(tmp_path):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    # Simulate a moved repo: rewrite pip's shebang to a nonexistent old path.
    pip = comp.venv / "bin" / "pip"
    if pip.is_file():
        lines = pip.read_text(encoding="utf-8").splitlines()
        lines[0] = "#!/nonexistent/old/repo/.venv/bin/python"
        pip.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert _venv_relocated(comp.venv) is True
    assert "venv relocated (pyvenv.cfg/shebang path stale)" in installer.detect_stale(comp)


def test_detect_stale_flags_requirements_fingerprint_drift(tmp_path):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    comp.requirements.write_text("# deps changed since install\n", encoding="utf-8")
    assert "dependency lock fingerprint mismatch" in installer.detect_stale(comp)


def test_detect_stale_flags_missing_interpreter(tmp_path):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    venv_python(comp.venv).unlink()
    assert installer.detect_stale(comp) == ["missing venv interpreter"]


def test_repair_rebuilds_only_stale_components(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    comp.requirements.write_text("# forces fingerprint drift\n", encoding="utf-8")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [comp])
    actions = installer.repair(rebuild=True, now=NOW)
    assert len(actions) == 1 and actions[0].ok and actions[0].action == "updated"
    assert installer.detect_stale(comp) == []   # fingerprint re-recorded, no longer stale


# --------------------------------------------------------------------------- #
# verify + uninstall + exit semantics                                         #
# --------------------------------------------------------------------------- #
def test_verify_reports_installed_and_not_installed(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    installed = _component(tmp_path, key="a", reqs="")
    missing = _component(tmp_path, key="b", reqs="", venv_name=".venv-b")
    assert installer.install_component(installed, offline=True, now=NOW).ok
    monkeypatch.setattr(installer, "select", lambda tiers=None: [installed, missing])
    report = {item["component"]: item for item in installer.verify()}
    assert report["a"]["ok"] is True and report["a"]["installed"] is True
    assert report["b"]["installed"] is False and report["b"]["reasons"] == ["not installed"]


def test_resync_plan_lists_only_what_a_post_pull_update_must_rebuild(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    current = _component(tmp_path, key="cur", tier="core", reqs="")
    drifted = _component(tmp_path, key="drift", tier="voice", reqs="", venv_name=".venv-drift")
    never_optional = _component(tmp_path, key="opt", tier="lab", reqs="", venv_name=".venv-opt")
    never_required = _component(tmp_path, key="req", tier="core", reqs="", venv_name=".venv-req")
    for comp in (current, drifted):
        assert installer.install_component(comp, offline=True, now=NOW).ok

    monkeypatch.setattr(installer, "select", lambda tiers=None: [current, drifted, never_optional])
    assert installer.resync_plan() == {}                       # a code-only pull: nothing

    drifted.requirements.write_text("# the pull changed these deps\n", encoding="utf-8")
    # the drifted optional tier is rebuilt; the never-installed optional one is install's job
    assert installer.resync_plan() == {"voice": ["drift: dependency lock fingerprint mismatch"]}

    monkeypatch.setattr(installer, "select", lambda tiers=None: [current, never_required])
    assert installer.resync_plan() == {"core": ["req: not installed"]}

    # an env with no recorded fingerprint cannot be shown current, so it is rebuilt
    del installer.manifest.component("cur")["requirements_fingerprint"]
    monkeypatch.setattr(installer, "select", lambda tiers=None: [current])
    assert installer.resync_plan() == {"core": ["cur: no requirements fingerprint on record"]}


def test_services_for_names_the_services_whose_envs_a_tier_rebuild_replaces(tmp_path):
    installer = _installer(tmp_path)
    assert installer.services_for(["core"]) == ["observatory", "ptyd"]
    # the lab's LiteLLM proxy is not a managed service: nothing to stop for it
    assert installer.services_for(["voice", "voice-in", "lab"]) == ["sidecar", "vtt"]


def test_uninstall_removes_only_manifest_owned_paths_never_user_data(tmp_path, monkeypatch):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    user_project = tmp_path / "my_project"
    user_project.mkdir()
    (user_project / "notes.md").write_text("mine", encoding="utf-8")

    dry = installer.uninstall(program_files=True, dry_run=True)
    assert any("would remove" in line for line in dry)
    assert comp.venv.exists()                       # dry-run touched nothing

    removed = installer.uninstall(program_files=True, user_data=True)
    assert not comp.venv.exists()                   # suite-owned venv gone
    assert user_project.exists()                    # user data never removed
    assert any("never removed" in line for line in removed)
    assert installer.manifest.component("fake") is None


def test_install_exit_semantics_core_failure_blocks_optional(tmp_path, monkeypatch):
    # Fake components exercise transaction semantics, not real ONNX platform
    # prerequisites (covered separately in test_macos_install_prerequisites.py).
    monkeypatch.setattr("suite_control.install.installation_checks", lambda tiers: [])
    installer = _installer(tmp_path)
    core = _component(tmp_path, key="core-x", tier="core", reqs="bad-pkg-zzz==0.0.0\n")
    opt = _component(tmp_path, key="voice-x", tier="voice", reqs="", venv_name=".venv-voice")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [core, opt])
    result = installer.install(offline=True, now=NOW)
    assert not result.core_ok
    actions = {c.key: c for c in result.components}
    assert actions["core-x"].action == "failed"
    assert actions["voice-x"].action == "skipped"   # optional skipped after core failure


def test_default_install_ends_on_a_loud_summary_when_an_optional_tier_fails(tmp_path, monkeypatch):
    # Exit stays 0 (core is fine, the suite runs) — but install.sh prints "done" right after,
    # so the voice failure must be restated at the END, not left as one line mid-scroll.
    lines: list[str] = []
    installer = _installer(tmp_path)
    installer.output = lines.append
    core = _component(tmp_path, key="core-x", tier="core")
    voice = _component(tmp_path, key="voice-x", tier="voice", venv_name=".venv-voice")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [core, voice])
    monkeypatch.setattr(installer, "preflight", lambda tiers=None: [])

    def fake_tier(comps, *, offline, now):
        return [ComponentResult(c.key, c.tier, True, "installed") if c.tier == "core"
                else ComponentResult(c.key, c.tier, False, "failed", "Kokoro synth smoke failed")
                for c in comps]

    monkeypatch.setattr(installer, "install_tier", fake_tier)
    result = installer.install(now=NOW)
    assert result.core_ok and not result.ok
    summary = lines[next(i for i, line in enumerate(lines) if line.startswith("WARN: the suite will run")):]
    assert "  voice-x (voice): Kokoro synth smoke failed" in summary
    assert any("Hold to talk" in line for line in summary)
    assert summary[-1].endswith("python3 suitectl.py install --tier voice")


def test_clean_default_install_prints_no_failure_summary(tmp_path, monkeypatch):
    lines: list[str] = []
    installer = _installer(tmp_path)
    installer.output = lines.append
    core = _component(tmp_path, key="core-x", tier="core")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [core])
    monkeypatch.setattr(installer, "preflight", lambda tiers=None: [])
    monkeypatch.setattr(installer, "install_tier", lambda comps, *, offline, now: [
        ComponentResult(c.key, c.tier, True, "installed") for c in comps])
    assert installer.install(now=NOW).ok
    assert not any(line.startswith(("WARN", "ERROR")) for line in lines)


# --------------------------------------------------------------------------- #
# real service boot smoke wiring (finding 2)                                   #
# --------------------------------------------------------------------------- #
def test_boot_recipe_wired_for_light_services_and_none_for_heavy(tmp_path):
    installer = _installer(tmp_path)
    py = Path("/nonexistent/python")
    # web/daemon services get a real boot recipe (health-checked on an ephemeral port)
    for key in ("ptyd", "observatory", "voice"):
        recipe = _boot_recipe(installer, installer.components[key], py)
        assert recipe is not None and recipe.health_path.startswith("/") and recipe.port > 0
    # observatory must boot WITHOUT its background poller/loop_engine (--lifespan off)
    obs = _boot_recipe(installer, installer.components["observatory"], py)
    assert "--lifespan" in obs.argv and "off" in obs.argv
    # heavy/model-loading + proxy components get an honest import-only smoke (no fake boot)
    for key in ("voice-in", "gpu-tts", "lab"):
        assert _boot_recipe(installer, installer.components[key], py) is None


def test_manifest_records_boot_honestly_import_only(tmp_path):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")          # service=None -> no boot recipe
    assert installer.install_component(comp, offline=True, now=NOW).ok
    smoke = installer.manifest.component("fake")["last_smoke"]
    assert smoke["ok"] is True and smoke["boot"] is False   # honest: import-only, no fake boot


# --------------------------------------------------------------------------- #
# asset existence + checksum in verify/repair (finding 3)                      #
# --------------------------------------------------------------------------- #
def test_verify_detects_missing_and_corrupt_recorded_assets(tmp_path):
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    asset = tmp_path / "model.bin"
    asset.write_bytes(b"weights")
    installer.manifest.record_asset("kokoro-onnx:x", {"name": "kokoro-onnx:x", "path": str(asset),
                                                      "sha256": sha256_file(asset), "component": "fake"})
    installer.manifest.data["components"]["fake"]["assets"] = ["kokoro-onnx:x"]
    assert installer.detect_stale(comp) == []                 # present + checksum ok
    asset.write_bytes(b"tampered-weights")
    assert any("corrupted asset" in r for r in installer.detect_stale(comp))
    asset.unlink()
    assert any("missing asset" in r for r in installer.detect_stale(comp))


# --------------------------------------------------------------------------- #
# preflight + OS-branch simulation (finding 5)                                 #
# --------------------------------------------------------------------------- #
def test_preflight_reports_python_git_disk_platform(tmp_path):
    checks = _installer(tmp_path).preflight()
    levels = {msg.split()[0]: level for level, msg in checks}
    text = " ".join(m for _, m in checks)
    assert "python" in text and "git" in text and "free" in text and "platform" in text
    assert all(level in {"ok", "warn", "error"} for level, _ in checks)


@pytest.mark.parametrize("system,arch,expect_warn", [
    ("Linux", "x86_64", False), ("Darwin", "arm64", True), ("Windows", "AMD64", True),
])
def test_preflight_platform_branches(tmp_path, monkeypatch, system, arch, expect_warn):
    import suite_control.install as mod
    monkeypatch.setattr(mod.platform, "system", lambda: system)
    monkeypatch.setattr(mod.platform, "machine", lambda: arch)
    checks = _installer(tmp_path).preflight()
    plat = [msg for level, msg in checks if "platform" in msg or "expected-ok-untested" in msg]
    assert plat and (("expected-ok-untested" in plat[0]) == expect_warn)


def test_rehome_scripts_rewrites_windows_script_payload(tmp_path, monkeypatch):
    import suite_control.install as mod
    venv = tmp_path / ".venv"
    (venv / "Scripts").mkdir(parents=True)
    script = venv / "Scripts" / "pip-script.py"
    launcher = venv / "Scripts" / "pip.exe"
    staged = tmp_path / "old" / "staging"
    old_path = str(staged).encode()
    script.write_bytes(b"#!" + old_path + b"/bin/python\nx\n")
    launcher.write_bytes(b"MZ#!" + old_path + b"/Scripts/python.exe\nPK\x03\x04")
    monkeypatch.setattr(mod, "WINDOWS", True)
    mod._rehome_scripts(venv, staged)
    assert str(staged).encode() not in script.read_bytes()
    assert str(venv).encode() in script.read_bytes()
    assert str(staged).encode() not in launcher.read_bytes()
    assert str(venv).encode() in launcher.read_bytes()


def test_venv_relocated_windows_uses_pyvenv_home(tmp_path, monkeypatch):
    import suite_control.install as mod
    venv = tmp_path / ".venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = /gone/python/bin\n", encoding="utf-8")
    monkeypatch.setattr(mod, "WINDOWS", True)
    assert mod._venv_relocated(venv) is True             # base python home missing
    (venv / "pyvenv.cfg").write_text(f"home = {sys.prefix}\n", encoding="utf-8")
    assert mod._venv_relocated(venv) is False            # home exists, no POSIX shebang check


# --------------------------------------------------------------------------- #
# CLI-level command coverage (finding 5)                                       #
# --------------------------------------------------------------------------- #
def _suitectl(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(_SUITECTL), "--root", str(root), "--config",
         str(root / "does-not-exist.toml"), *args],
        capture_output=True, text=True,
        env={**os.environ, "SUITECTL_NO_BROWSER": "1"},
    )


def test_cli_verify_explicit_optional_tier_is_nonzero_when_missing(tmp_path):
    out = _suitectl(tmp_path, "verify", "--tier", "voice")
    assert out.returncode == 1 and "not-installed" in out.stdout


def test_cli_verify_json_is_nonzero_and_well_formed_when_core_absent(tmp_path):
    out = _suitectl(tmp_path, "verify", "--json")
    assert out.returncode == 1                     # core absent => hard fail, exactly
    report = json.loads(out.stdout)
    assert report and {"component", "tier", "ok", "installed"} <= set(report[0])
    assert all(item["ok"] is False for item in report)


def test_cli_repair_no_rebuild_on_clean_root_succeeds(tmp_path):
    out = _suitectl(tmp_path, "repair", "--no-rebuild")
    assert out.returncode == 0


def test_cli_uninstall_dry_run_succeeds_and_removes_nothing(tmp_path):
    (tmp_path / "keep_me").mkdir()
    out = _suitectl(tmp_path, "uninstall", "--program-files", "--dry-run")
    assert out.returncode == 0
    assert (tmp_path / "keep_me").exists()


def test_full_lifecycle_install_verify_update_repair_uninstall(tmp_path, monkeypatch):
    """Finding 4: a real end-to-end lifecycle with EXACT outcomes and state transitions.

    Driven through the Installer API (the same code path the CLI calls) with a real
    venv build, so every step's success and on-disk effect is asserted — no
    'either exit code is fine' escape hatch.
    """
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [comp])

    # install -> succeeds, env really exists, manifest records it
    first = installer.install(offline=True, now=NOW)
    assert first.ok and first.core_ok and first.preflight_ok
    assert [c.action for c in first.components] == ["installed"]
    assert venv_python(comp.venv).is_file()
    assert installer.manifest.component("fake")["venv_path"] == str(comp.venv)

    # verify -> ok
    assert installer.verify() == [{"component": "fake", "tier": "core", "installed": True,
                                   "ok": True, "optional": False, "reasons": []}]

    # update -> succeeds and reports the existing env as UPDATED (not re-installed)
    second = installer.update(offline=True, now=NOW)
    assert second.ok and [c.action for c in second.components] == ["updated"]
    assert venv_python(comp.venv).is_file()

    # repair on a healthy env -> nothing to do
    assert installer.repair(rebuild=True, now=NOW) == []

    # repair on a STALE env -> rebuilds it transactionally and clears the staleness
    comp.requirements.write_text("# dependency drift\n", encoding="utf-8")
    assert installer.detect_stale(comp) == ["dependency lock fingerprint mismatch"]
    repaired = installer.repair(rebuild=True, now=NOW)
    assert len(repaired) == 1 and repaired[0].ok and repaired[0].action == "updated"
    assert installer.detect_stale(comp) == []

    # uninstall -> env really gone, manifest forgotten, verify flips to not-installed
    installer.uninstall(program_files=True)
    assert not comp.venv.exists()
    assert installer.manifest.component("fake") is None
    assert installer.verify()[0]["installed"] is False


# --------------------------------------------------------------------------- #
# crash recovery (finding 1) + disk gate (finding 3)                           #
# --------------------------------------------------------------------------- #
_KILL_CHILD = """
import os, sys
sys.path.insert(0, {repo!r})
import suite_control.txn as mod      # B6: _move + EnvPromotion both live here
from pathlib import Path
real = mod._move
calls = {{"n": 0}}
def killer(src, dst):
    calls["n"] += 1
    real(src, dst)              # perform the real move ...
    if calls["n"] == {kill_on}:
        os._exit({code})        # ... then die uncatchably (power-loss / SIGKILL analogue)
mod._move = killer
mod.EnvPromotion(Path({active!r}), Path({staging!r}), Path({backup!r})).run(lambda _a: None)
"""


def test_uncatchable_kill_mid_promotion_is_recovered_on_next_invocation(tmp_path):
    """Finding 1: a killed process cannot roll itself back, so the journal must let the
    NEXT suitectl invocation restore the previous env before it reports or acts."""
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    (comp.venv / "SENTINEL").write_text("v1", encoding="utf-8")

    staging = tmp_path / ".venv.staging-kill"
    staging.mkdir()
    (staging / "NEW").write_text("new", encoding="utf-8")
    backup = tmp_path / ".venv.backup-kill"
    installer._txn_begin("core", [{"component": "fake", "active": str(comp.venv),
                                  "staging": str(staging), "backup": str(backup),
                                  "had_active": True}])

    repo = str(Path(__file__).resolve().parents[1])
    child = subprocess.run(
        [sys.executable, "-c", _KILL_CHILD.format(repo=repo, active=str(comp.venv),
                                                  staging=str(staging), backup=str(backup),
                                                  kill_on=1, code=77)],
        capture_output=True, text=True,
    )
    assert child.returncode == 77                        # died mid-promotion, uncatchably
    assert not comp.venv.exists() and backup.exists()    # no active env right now

    # The next invocation must heal it BEFORE reporting.
    report = Installer(installer.config, output=lambda *_: None).verify()
    assert comp.venv.exists() and (comp.venv / "SENTINEL").read_text() == "v1"
    assert not backup.exists() and not staging.exists()
    assert report and report[0]["component"] in {"ptyd", "fake", "observatory"}
    assert not (tmp_path / ".suite_install_logs" / "tier.core.txn.json").exists()


def test_kill_after_promotion_but_before_verification_restores_old_env(tmp_path):
    """Finding 1 (rework #3): dying AFTER staging->active but before verification leaves
    BOTH active(new) and backup(old) on disk. That state must NOT be read as success —
    the new env never passed final validation, so the known-good backup must be
    restored and the unverified env preserved aside, never deleted."""
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    (comp.venv / "OLD").write_text("old-good", encoding="utf-8")

    staging = tmp_path / ".venv.staging-kill2"
    staging.mkdir()
    (staging / "NEW").write_text("new-unverified", encoding="utf-8")
    backup = tmp_path / ".venv.backup-kill2"
    installer._txn_begin("core", [{"component": "fake", "active": str(comp.venv),
                                  "staging": str(staging), "backup": str(backup),
                                  "had_active": True}])

    repo = str(Path(__file__).resolve().parents[1])
    child = subprocess.run(
        [sys.executable, "-c", _KILL_CHILD.format(repo=repo, active=str(comp.venv),
                                                  staging=str(staging), backup=str(backup),
                                                  kill_on=2, code=78)],
        capture_output=True, text=True,
    )
    assert child.returncode == 78
    # The ambiguous state the old recovery mis-read as "completed":
    assert (comp.venv / "NEW").exists() and (backup / "OLD").exists()

    Installer(installer.config, output=lambda *_: None).verify()

    # The known-good previous env is back, and the unverified env was preserved, not kept.
    assert (comp.venv / "OLD").read_text() == "old-good"
    assert not (comp.venv / "NEW").exists()
    assert not backup.exists()
    preserved = tmp_path / "..venv.failed"
    assert (preserved / "NEW").read_text() == "new-unverified"   # evidence, never deleted
    assert not (tmp_path / ".suite_install_logs" / "tier.core.txn.json").exists()


def test_verified_phase_lets_recovery_keep_the_new_env(tmp_path):
    """The other side of finding 1: once TXN_VERIFIED is durably journalled the new env
    DID pass validation, so recovery finishes the cleanup instead of rolling back."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    (comp.venv / "NEW").write_text("new-verified", encoding="utf-8")
    backup = tmp_path / ".venv.backup-verified"
    backup.mkdir()
    (backup / "OLD").write_text("old", encoding="utf-8")
    staging = tmp_path / ".venv.staging-verified"
    installer._txn_begin("core", [{"component": "fake", "active": str(comp.venv),
                                  "staging": str(staging), "backup": str(backup),
                                  "had_active": True}])
    installer._txn_commit_decision("core", {}, NOW)    # the tier decision was durable

    Installer(installer.config, output=lambda *_: None).verify()
    assert (comp.venv / "NEW").read_text() == "new-verified"   # kept
    assert not backup.exists()                                  # cleanup finished


def test_insufficient_disk_is_an_error_that_refuses_all_mutation(tmp_path, monkeypatch):
    """Finding 3: preflight is a GATE — a full disk must refuse staging, not warn."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [comp])
    called: list[str] = []
    monkeypatch.setattr(installer, "install_component",
                        lambda c, **kw: called.append(c.key))
    monkeypatch.setattr(mod.shutil, "disk_usage",
                        lambda _p: os.statvfs_result if False else type(
                            "DU", (), {"free": 0, "total": 100, "used": 100})())
    result = installer.install(offline=True, now=NOW)
    assert called == []                     # nothing staged, nothing mutated
    assert result.preflight_ok is False
    assert result.core_ok is False and result.ok is False
    assert not comp.venv.exists()


# --------------------------------------------------------------------------- #
# gpu-tts must provision EVERY model the runtime preloads (finding 2, rework #3)
# --------------------------------------------------------------------------- #
def _fake_snapshot(cache: Path, repo: str, *, weights: bool = True, incomplete: bool = False,
                   dangling: bool = False) -> Path:
    repo_dir = cache / "hub" / ("models--" + repo.replace("/", "--"))
    snap = repo_dir / "snapshots" / "deadbeef"
    snap.mkdir(parents=True)
    (repo_dir / "blobs").mkdir(parents=True, exist_ok=True)
    (snap / "config.json").write_text("{}", encoding="utf-8")
    if weights:
        (snap / "model.safetensors").write_bytes(b"w" * 32)
    if incomplete:
        (repo_dir / "blobs" / "abc123.incomplete").write_bytes(b"partial")
    if dangling:
        (snap / "ghost.safetensors").symlink_to(repo_dir / "blobs" / "missing-blob")
    return snap


def _stub_python(tmp_path: Path, *, loads: bool) -> Path:
    """A fake interpreter standing in for the heavy chatterbox venv: its 'load smoke'
    either succeeds or fails, which is the only thing _gpu_tts_assets asks of it."""
    stub = tmp_path / ("stub_python_ok" if loads else "stub_python_bad")
    stub.write_text("#!/bin/sh\nexit %d\n" % (0 if loads else 1), encoding="utf-8")
    stub.chmod(0o755)
    return stub


def test_gpu_tts_rejects_an_original_only_cache(tmp_path):
    """server.py preloads original AND turbo; an original-only cache must not pass."""
    from suite_control.install import _gpu_tts_assets
    installer = _installer(tmp_path)
    _fake_snapshot(installer.config.hf_cache, "ResembleAI/chatterbox")   # turbo absent
    env = installer.install_env(offline=True)
    with pytest.raises(OfflineError, match="turbo"):
        _gpu_tts_assets(installer, _stub_python(tmp_path, loads=True), env, True)


def test_gpu_tts_accepts_both_models_and_records_each(tmp_path):
    from suite_control.install import _gpu_tts_assets
    installer = _installer(tmp_path)
    _fake_snapshot(installer.config.hf_cache, "ResembleAI/chatterbox")
    _fake_snapshot(installer.config.hf_cache, "ResembleAI/chatterbox-turbo")
    env = installer.install_env(offline=True)
    # Present AND loadable: nothing is prefetched, but the cache still has to prove
    # itself by loading before it is recorded.
    assets = _gpu_tts_assets(installer, _stub_python(tmp_path, loads=True), env, True)
    assert [a["name"] for a in assets] == ["chatterbox:original", "chatterbox:turbo"]
    assert all(a["fingerprint"] for a in assets)
    assert assets[0]["version"] == "ResembleAI/chatterbox"
    assert assets[1]["version"] == "ResembleAI/chatterbox-turbo"


@pytest.mark.parametrize("flaw", ["incomplete", "dangling", "no-weights"])
def test_gpu_tts_rejects_an_unsound_snapshot(tmp_path, flaw):
    """'The directory exists' is not a contract: an aborted fetch only fails at load."""
    from suite_control.install import _gpu_tts_assets
    installer = _installer(tmp_path)
    cache = installer.config.hf_cache
    _fake_snapshot(cache, "ResembleAI/chatterbox")
    _fake_snapshot(cache, "ResembleAI/chatterbox-turbo",
                   weights=(flaw != "no-weights"),
                   incomplete=(flaw == "incomplete"),
                   dangling=(flaw == "dangling"))
    with pytest.raises(OfflineError, match="turbo"):
        _gpu_tts_assets(installer, _stub_python(tmp_path, loads=True),
                        installer.install_env(offline=True), True)


def test_verify_detects_a_wiped_chatterbox_snapshot(tmp_path):
    """The recorded snapshot asset must be re-validated by verify/repair, not assumed."""
    from suite_control.install import _gpu_tts_assets
    installer = _installer(tmp_path)
    comp = _component(tmp_path, key="gpu", tier="gpu-tts", reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    cache = installer.config.hf_cache
    _fake_snapshot(cache, "ResembleAI/chatterbox")
    snap = _fake_snapshot(cache, "ResembleAI/chatterbox-turbo")
    assets = _gpu_tts_assets(installer, _stub_python(tmp_path, loads=True),
                             installer.install_env(offline=True), True)
    for asset in assets:
        installer.manifest.record_asset(asset["name"], {**asset, "component": "gpu"})
    installer.manifest.data["components"]["gpu"]["assets"] = [a["name"] for a in assets]
    assert installer.detect_stale(comp) == []
    (snap / "model.safetensors").unlink()          # a wiped/truncated cache
    stale = installer.detect_stale(comp)
    assert any("chatterbox:turbo" in reason for reason in stale)


# --------------------------------------------------------------------------- #
# the verified marker may only follow a COMPLETELY finished env (rework #4)     #
# --------------------------------------------------------------------------- #
def test_verified_marker_is_only_written_after_scripts_are_rehomed(tmp_path, monkeypatch):
    """Finding 1: TXN_VERIFIED authorises dropping the known-good backup, so at the
    moment it is written the env must already be complete — re-homed off the staging
    path and able to run its console scripts from the final path."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    seen: dict = {}
    real_commit = installer._txn_commit_decision

    def spy(tier, entries, now):
        pip = comp.venv / "bin" / "pip"
        seen["stale_staging_reference"] = "staging" in pip.read_text(errors="replace")
        seen["pip_runs"] = subprocess.run([str(pip), "--version"],
                                          capture_output=True).returncode == 0
        seen["backup_still_present"] = bool(list(tmp_path.glob("*.backup-*")))
        return real_commit(tier, entries, now)

    monkeypatch.setattr(installer, "_txn_commit_decision", spy)
    assert installer.install_component(comp, offline=True, now=NOW).ok   # fresh install
    assert installer.install_component(comp, offline=True, now=NOW).ok   # update: has a backup
    assert seen["stale_staging_reference"] is False   # re-homed BEFORE the marker
    assert seen["pip_runs"] is True                   # runs from the FINAL path
    assert seen["backup_still_present"] is True       # backup not dropped until after


def test_kill_right_after_verified_marker_leaves_a_runnable_env(tmp_path):
    """Finding 1 (the auditor's repro, against the fixed ordering): a kill immediately
    after the durable verified marker lets recovery keep the new env and drop the
    backup — which is only safe because the env is already complete. Prove it: after
    recovery the promoted venv's pip must RUN, with no staging reference."""
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    (comp.venv / "OLD_MARKER").write_text("old", encoding="utf-8")

    repo = str(Path(__file__).resolve().parents[1])
    child_src = f"""
import os, sys
sys.path.insert(0, {repo!r})
from pathlib import Path
import suite_control.install as mod
from suite_control.config import load_config
cfg = load_config({str(tmp_path)!r}, environ={{"PATH": os.environ.get("PATH", "")}})
inst = mod.Installer(cfg, output=lambda *a: None)
comp = mod.Component("fake", "core", None, Path({str(comp.venv)!r}),
                     Path({str(comp.requirements)!r}), ())
real = inst._txn_commit_decision
def killer(tier, entries, now):
    real(tier, entries, now)
    os._exit(79)              # die the instant the tier commit decision is durable
inst._txn_commit_decision = killer
inst.install_component(comp, offline=True, now="t")
"""
    child = subprocess.run([sys.executable, "-c", child_src], capture_output=True, text=True)
    assert child.returncode == 79, child.stderr[-400:]
    assert list(tmp_path.glob("*.backup-*"))          # cleanup never ran

    Installer(installer.config, output=lambda *_: None).verify()

    assert not list(tmp_path.glob("*.backup-*"))      # recovery finished the cleanup
    assert not (comp.venv / "OLD_MARKER").exists()        # the NEW env was kept
    pip = comp.venv / "bin" / "pip"
    assert "staging" not in pip.read_text(errors="replace")
    assert subprocess.run([str(pip), "--version"], capture_output=True).returncode == 0


def test_rehome_write_failure_rolls_back_to_the_previous_env(tmp_path, monkeypatch):
    """Finding 1: a re-home failure must be fatal, not swallowed — it means the new env
    is broken, so the previous one has to come back."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    comp = _component(tmp_path, reqs="")
    assert installer.install_component(comp, offline=True, now=NOW).ok
    (comp.venv / "SENTINEL").write_text("previous", encoding="utf-8")

    def boom(_venv, _staged_from):
        raise RuntimeError("re-home could not rewrite bin/pip: disk full")

    monkeypatch.setattr(mod, "_rehome_scripts", boom)
    result = installer.install_component(comp, offline=True, now=NOW)
    assert not result.ok and "rolled back" in result.detail
    assert (comp.venv / "SENTINEL").read_text() == "previous"   # previous env restored
    assert not list(tmp_path.glob("*.backup-*"))
    assert not (tmp_path / ".suite_install_logs" / "tier.core.txn.json").exists()


# --------------------------------------------------------------------------- #
# gpu-tts provisions the server's CAPABILITY set, not the preload subset        #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("preload", ["original", "", "turbo"])
def test_gpu_tts_requires_both_models_whatever_the_preload_subset(tmp_path, preload):
    """Finding 2: CHATTERBOX_PRELOAD only picks what loads eagerly; server.py:62
    advertises MODELS=(original,turbo) and loads either lazily on request, so a
    narrower preload must not narrow what is installed."""
    from suite_control.install import _gpu_tts_assets
    (tmp_path / "suite.local.toml").write_text(
        f'[models]\nchatterbox_preload = "{preload}"\n', encoding="utf-8")
    installer = _installer(tmp_path)
    assert installer.config.chatterbox_preload == preload
    _fake_snapshot(installer.config.hf_cache, "ResembleAI/chatterbox")   # turbo absent
    with pytest.raises(OfflineError, match="turbo"):
        _gpu_tts_assets(installer, _stub_python(tmp_path, loads=True),
                        installer.install_env(offline=True), True)


def test_gpu_tts_installs_both_models_even_when_preload_is_narrow(tmp_path):
    from suite_control.install import _gpu_tts_assets
    (tmp_path / "suite.local.toml").write_text(
        '[models]\nchatterbox_preload = "original"\n', encoding="utf-8")
    installer = _installer(tmp_path)
    _fake_snapshot(installer.config.hf_cache, "ResembleAI/chatterbox")
    _fake_snapshot(installer.config.hf_cache, "ResembleAI/chatterbox-turbo")
    assets = _gpu_tts_assets(installer, _stub_python(tmp_path, loads=True),
                             installer.install_env(offline=True), True)
    assert [a["name"] for a in assets] == ["chatterbox:original", "chatterbox:turbo"]


# --------------------------------------------------------------------------- #
# the transaction is per TIER, not per component (finding 2, rework #5)         #
# --------------------------------------------------------------------------- #
def test_a_failing_component_leaves_the_whole_tier_at_its_pre_transaction_state(tmp_path, monkeypatch):
    """The auditor's repro: component one builds fine, component two's dependency does
    not exist. Plan D4 — a tier that fails installs NOTHING of itself, so one must not
    be promoted or recorded."""
    installer = _installer(tmp_path)
    one = _component(tmp_path, key="one", tier="core", reqs="", venv_name=".venv-one")
    two = _component(tmp_path, key="two", tier="core", venv_name=".venv-two",
                     reqs="definitely-not-a-real-package-atomicity==9.9.9\n")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [one, two])

    result = installer.install(["core"], offline=True, now=NOW)

    assert result.core_ok is False and result.ok is False
    actions = {c.key: c.action for c in result.components}
    assert actions["two"] == "failed"
    assert actions["one"] == "skipped"            # never promoted: the tier aborted first
    assert not one.venv.exists()                  # pre-transaction state, exactly
    assert installer.manifest.component("one") is None
    assert installer.manifest.component("two") is None
    assert list(tmp_path.glob("*.staging-*")) == []   # every staged env discarded
    assert list(tmp_path.glob("*.backup-*")) == []


def test_tier_rollback_restores_an_already_promoted_component(tmp_path, monkeypatch):
    """When a LATER component fails its post-promotion validation, an EARLIER component
    that already promoted+verified must be rolled back to its previous env — its backup
    may not be dropped until the whole tier passes."""
    installer = _installer(tmp_path)
    one = _component(tmp_path, key="one", tier="core", reqs="", venv_name=".venv-one")
    two = _component(tmp_path, key="two", tier="core", reqs="", venv_name=".venv-two")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [one, two])
    assert installer.install(["core"], offline=True, now=NOW).ok        # both installed
    (one.venv / "SENTINEL").write_text("tier-1", encoding="utf-8")
    first_manifest = dict(installer.manifest.component("one"))

    real_verify = installer._verify_promoted

    def verify_but_fail_two(comp):
        if comp.key == "two":
            raise RuntimeError("component two failed its post-promotion validation")
        return real_verify(comp)

    monkeypatch.setattr(installer, "_verify_promoted", verify_but_fail_two)
    result = installer.install(["core"], offline=True, now=NOW)

    assert result.core_ok is False
    actions = {c.key: c.action for c in result.components}
    assert actions["two"] == "failed"
    assert actions["one"] == "rolled-back"        # undone because its TIER failed
    # one is back to exactly what it was before this transaction
    assert (one.venv / "SENTINEL").read_text() == "tier-1"
    assert installer.manifest.component("one") == first_manifest
    assert list(tmp_path.glob("*.staging-*")) == []
    assert list(tmp_path.glob("*.backup-*")) == []
    assert not list((tmp_path / ".suite_install_logs").glob("tier.*.txn.json"))


# --------------------------------------------------------------------------- #
# a cache is UNTRUSTED until independently validated (finding 1, rework #5)     #
# --------------------------------------------------------------------------- #
def test_gpu_tts_rejects_garbage_weights_that_cannot_load(tmp_path):
    """The auditor's REPRO B: both snapshots are structurally perfect but the weight
    file is garbage. A weight-shaped filename proves nothing — only loading does."""
    from suite_control.install import _gpu_tts_assets
    installer = _installer(tmp_path)
    for repo in ("ResembleAI/chatterbox", "ResembleAI/chatterbox-turbo"):
        snap = _fake_snapshot(installer.config.hf_cache, repo)
        (snap / "model.safetensors").write_bytes(b"NOT A MODEL - CORRUPT BYTES")
    with pytest.raises(DownloadError, match="does not load"):
        _gpu_tts_assets(installer, _stub_python(tmp_path, loads=False),
                        installer.install_env(offline=True), True)
    assert installer.manifest.data["assets"] == {}      # nothing recorded/fingerprinted


def _onnx_model(dtypes: list[int]) -> bytes:
    """A minimal REAL ONNX protobuf whose graph has one initializer per dtype in `dtypes`.

    Hand-built rather than mocked: the check reads the wire format, so a fake that isn't real
    protobuf would prove nothing. Layout is the spec's — ModelProto.graph=7 {GraphProto.initializer=5
    {TensorProto.data_type=2}}.
    """
    def varint(n: int) -> bytes:
        out = bytearray()
        while True:
            b = n & 0x7F
            n >>= 7
            out.append(b | (0x80 if n else 0))
            if not n:
                return bytes(out)

    def tag(fno: int, wt: int) -> bytes:
        return varint((fno << 3) | wt)

    inits = b""
    for dt in dtypes:
        tensor = tag(2, 0) + varint(dt)                 # TensorProto.data_type
        inits += tag(5, 2) + varint(len(tensor)) + tensor   # GraphProto.initializer
    return tag(7, 2) + varint(len(inits)) + inits           # ModelProto.graph


# The model payload is a REAL minimal fp32 ONNX graph, not opaque bytes: _warm_kokoro now runs the
# Tier-0 dtype census on it, so a fixture that is not a parseable fp32 graph is (correctly) refused.
_KOKORO_GOOD = {"kokoro-v1.0.onnx": _onnx_model([1] * 10 + [7] * 2),
                "voices-v1.0.bin": b"GOOD-VOICES-BYTES"}


def _kokoro_pin(monkeypatch, mod, payloads=None):
    """Pin the two kokoro-onnx assets to the sha256 of the test's OWN bytes.

    The real pins are of ~116 MB of release files; pinning the fakes keeps the pin CHECK real
    (it is the same sha256 arithmetic on real bytes) without a download."""
    payloads = payloads or _KOKORO_GOOD
    monkeypatch.setattr(mod, "KOKORO_ASSET_SHA256",
                        {n: hashlib.sha256(b).hexdigest() for n, b in payloads.items()})
    return payloads


def _kokoro_fake_download(monkeypatch, mod, payloads, log=None):
    """Stand in for the network: write the payload the URL names into the staging path."""
    def fake(url, dest, *, sha256=None, offline=False, timeout=None, **kw):
        name = url.rsplit("/", 1)[-1]
        if offline:                       # mirror download_file's own contract
            raise OfflineError(f"offline: {url}")
        if log is not None:
            log.append(name)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payloads[name])
        return dest
    monkeypatch.setattr(mod, "download_file", fake)


def test_preexisting_corrupt_kokoro_asset_is_rejected_not_recorded(tmp_path, monkeypatch):
    """The auditor's REPRO, ported to the onnx assets: a corrupt model already on disk must be
    rejected on its pinned sha256 — its corrupt hash must never become the integrity baseline."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    _kokoro_pin(monkeypatch, mod)
    assets = installer.config.kokoro_assets
    assets.mkdir(parents=True)
    (assets / mod.KOKORO_MODEL_NAME).write_bytes(b"CORRUPT KOKORO MODEL")
    with pytest.raises(OfflineError, match="pinned sha256"):
        mod._warm_kokoro(installer, Path("/missing-python"),
                         installer.install_env(offline=True), True)
    assert installer.manifest.data["assets"] == {}      # nothing recorded


def test_missing_kokoro_asset_offline_is_honest(tmp_path, monkeypatch):
    """Offline with no asset at all: an explicit "re-run with network access", not a stack trace."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    _kokoro_pin(monkeypatch, mod)
    with pytest.raises(OfflineError, match="missing"):
        mod._warm_kokoro(installer, Path("/missing-python"),
                         installer.install_env(offline=True), True)
    assert installer.manifest.data["assets"] == {}


def test_corrupt_kokoro_asset_is_quarantined_never_deleted(tmp_path, monkeypatch):
    """A rejected asset is set aside for the operator rather than destroyed (a false negative
    here already cost a real model once)."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    payloads = _kokoro_pin(monkeypatch, mod)
    _kokoro_fake_download(monkeypatch, mod, payloads)
    monkeypatch.setattr(mod, "_kokoro_load_defect", lambda *a, **k: None)
    assets = installer.config.kokoro_assets
    assets.mkdir(parents=True)
    model = assets / mod.KOKORO_MODEL_NAME
    model.write_bytes(b"looks-corrupt-to-the-pin")
    records = mod._warm_kokoro(installer, Path("/unused"),
                               installer.install_env(offline=False), False)
    # the operator's bytes are preserved beside the refetched good ones, never removed
    assert (assets / (mod.KOKORO_MODEL_NAME + ".corrupt")).read_bytes() == b"looks-corrupt-to-the-pin"
    assert model.read_bytes() == payloads[mod.KOKORO_MODEL_NAME]
    assert {r["validated_by"] for r in records} == {"pinned sha256 + synth smoke"}


def test_kokoro_records_freshly_fetched_assets_as_validated(tmp_path, monkeypatch):
    """Both assets are fetched, proven by a real synth smoke, and only THEN recorded."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    payloads = _kokoro_pin(monkeypatch, mod)
    fetched = []
    _kokoro_fake_download(monkeypatch, mod, payloads, log=fetched)
    monkeypatch.setattr(mod, "_kokoro_load_defect", lambda *a, **k: None)
    records = mod._warm_kokoro(installer, Path("/unused"),
                               installer.install_env(offline=False), False)
    assert sorted(fetched) == sorted(payloads)                  # model AND voices file
    assert {r["name"] for r in records} == {f"kokoro-onnx:{n}" for n in payloads}
    for r in records:
        assert r["validated_by"] == "pinned sha256 + synth smoke"
        # the recorded baseline is the PIN — i.e. the hash the bytes were verified against
        assert r["sha256"] == hashlib.sha256(payloads[r["version"]]).hexdigest()
        assert r["bytes"] == len(payloads[r["version"]])


def test_kokoro_existing_matching_assets_are_not_refetched(tmp_path, monkeypatch):
    """A file whose bytes already match the pin is reused — no network, no churn."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    payloads = _kokoro_pin(monkeypatch, mod)
    fetched = []
    _kokoro_fake_download(monkeypatch, mod, payloads, log=fetched)
    monkeypatch.setattr(mod, "_kokoro_load_defect", lambda *a, **k: None)
    assets = installer.config.kokoro_assets
    assets.mkdir(parents=True)
    for name, blob in payloads.items():
        (assets / name).write_bytes(blob)
    records = mod._warm_kokoro(installer, Path("/unused"),
                               installer.install_env(offline=True), True)
    assert fetched == []                                        # nothing downloaded
    assert {r["validated_by"] for r in records} == {"existing file: pinned sha256 + synth smoke"}


def test_kokoro_smoke_covers_every_configured_voice(tmp_path, monkeypatch):
    """The male voice (am_michael) is only real if the install PROVES it synthesizes — the
    voices file carrying it is not evidence that the engine can speak it."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    payloads = _kokoro_pin(monkeypatch, mod)
    _kokoro_fake_download(monkeypatch, mod, payloads)
    seen = {}

    def smoke(_py, voices, _env, assets_dir):
        seen["voices"] = list(voices)
        return None

    monkeypatch.setattr(mod, "_kokoro_load_defect", smoke)
    mod._warm_kokoro(installer, Path("/unused"), installer.install_env(offline=False), False)
    assert seen["voices"] == ["af_heart", "am_michael"]      # both shipped voices, deduped




def test_kokoro_identity_check_accepts_a_pure_fp32_graph(tmp_path):
    """The clean case: FLOAT/INT64/INT32 initializers only — the shape of the shipped model."""
    import suite_control.install as mod
    model = tmp_path / "kokoro-v1.0.onnx"
    model.write_bytes(_onnx_model([1] * 507 + [7] * 45 + [6] * 2))    # FLOAT, INT64, INT32
    assert mod._onnx_initializer_dtypes(model) == {"FLOAT": 507, "INT64": 45, "INT32": 2}
    assert mod._kokoro_identity_defect(model) is None


def test_kokoro_identity_check_FIRES_on_a_mislabelled_quantized_graph(tmp_path):
    """THE POINT OF TIER-0: a check that never fires is not a check.

    This is the artifact that actually shipped — the release's "fp16" file, which carries ZERO
    float16 tensors and is really a mixed uint8/int8 graph (709 FLOAT / 128 UINT8 / 100 INT8,
    counted in this tree). Its sha256 pin MATCHED and every integrity check passed, because a
    checksum proves which bytes you got, never what they are."""
    import suite_control.install as mod
    model = tmp_path / "kokoro-v1.0.onnx"
    model.write_bytes(_onnx_model([1] * 709 + [2] * 128 + [3] * 100))   # FLOAT, UINT8, INT8
    defect = mod._kokoro_identity_defect(model)
    assert defect is not None                       # it FIRES
    assert "128 UINT8" in defect and "100 INT8" in defect
    assert "not the pure-fp32 graph" in defect


def test_kokoro_identity_check_FIRES_on_a_true_fp16_graph(tmp_path):
    """A genuine fp16 graph is refused too — on this host it produces all-NaN output at no speedup."""
    import suite_control.install as mod
    model = tmp_path / "kokoro-v1.0.onnx"
    model.write_bytes(_onnx_model([10] * 499 + [1] * 8))                # FLOAT16 + a little FLOAT
    defect = mod._kokoro_identity_defect(model)
    assert defect is not None and "499 FLOAT16" in defect


def test_kokoro_identity_check_rejects_a_non_model(tmp_path):
    import suite_control.install as mod
    model = tmp_path / "kokoro-v1.0.onnx"
    model.write_bytes(b"not an onnx file at all")
    assert mod._kokoro_identity_defect(model) is not None    # never silently "clean"


def test_kokoro_identity_failure_FAILS_the_install_and_is_not_degradable(tmp_path, monkeypatch):
    """A mislabelled artifact must FAIL the install, not be recorded, unlike a failed
    fetch does: _voice_assets catches (OfflineError, DownloadError), so the identity error is
    deliberately NEITHER — otherwise the wrong engine ships quietly."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    assert not issubclass(mod.ArtifactIdentityError, mod.DownloadError)
    installer = _installer(tmp_path)
    payloads = _kokoro_pin(monkeypatch, mod, {
        "kokoro-v1.0.onnx": _onnx_model([1] * 10 + [3] * 4),   # a QUANTIZED graph passing its pin
        "voices-v1.0.bin": b"GOOD-VOICES-BYTES",
    })
    _kokoro_fake_download(monkeypatch, mod, payloads)
    monkeypatch.setattr(mod, "_kokoro_load_defect", lambda *a, **k: None)   # the synth would pass
    with pytest.raises(mod.ArtifactIdentityError, match="refusing to install kokoro"):
        mod._warm_kokoro(installer, Path("/unused"), installer.install_env(offline=False), False)
    assert installer.manifest.data["assets"] == {}      # nothing recorded


def test_kokoro_smoke_failure_is_not_recorded(tmp_path, monkeypatch):
    """Bytes matching the pin prove the file is the one we meant, NOT that it synthesizes.
    A failing smoke must sink the asset record rather than bless an unusable voice."""
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    payloads = _kokoro_pin(monkeypatch, mod)
    _kokoro_fake_download(monkeypatch, mod, payloads)
    monkeypatch.setattr(mod, "_kokoro_load_defect", lambda *a, **k: "espeak data missing")
    with pytest.raises(DownloadError, match="espeak data missing"):
        mod._warm_kokoro(installer, Path("/unused"),
                         installer.install_env(offline=False), False)
    assert installer.manifest.data["assets"] == {}      # nothing recorded


# --------------------------------------------------------------------------- #
# tier atomicity across a crash, refusals and assets (rework #6)                #
# --------------------------------------------------------------------------- #
def test_crash_between_component_marks_cannot_split_the_tier(tmp_path):
    """Finding 1: ONE durable decision per tier. There is no window where component one
    is committed and component two is not — recovery is always all-OLD or all-NEW."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    one = _component(tmp_path, key="one", tier="core", reqs="", venv_name=".venv-one")
    two = _component(tmp_path, key="two", tier="core", reqs="", venv_name=".venv-two")
    for comp, tag in ((one, "OLD-one"), (two, "OLD-two")):
        comp.venv.mkdir()
        (comp.venv / "MARK").write_text(tag, encoding="utf-8")
    entries = []
    for comp in (one, two):
        staging = tmp_path / f".stg-{comp.key}"
        staging.mkdir()
        (staging / "MARK").write_text(f"NEW-{comp.key}", encoding="utf-8")
        backup = tmp_path / f".bak-{comp.key}"
        entries.append({"component": comp.key, "active": str(comp.venv),
                        "staging": str(staging), "backup": str(backup), "had_active": True})
    installer._txn_begin("core", entries)
    for comp, entry in zip((one, two), entries):        # both promoted, tier NOT committed
        mod.EnvPromotion(comp.venv, Path(entry["staging"]), Path(entry["backup"])).run(lambda _a: None)
    assert (one.venv / "MARK").read_text() == "NEW-one"
    assert (two.venv / "MARK").read_text() == "NEW-two"

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    # No durable commit => the WHOLE tier goes back to OLD. Never one NEW + one OLD.
    assert (one.venv / "MARK").read_text() == "OLD-one"
    assert (two.venv / "MARK").read_text() == "OLD-two"
    assert not list((tmp_path / ".suite_install_logs").glob("tier.*.txn.json"))


def test_committed_tier_recovers_every_component_forward(tmp_path):
    """The other side: once the tier's single decision is durable, recovery keeps ALL
    components' new envs and drops ALL backups."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    entries = []
    for key in ("one", "two"):
        active = tmp_path / f".venv-{key}"
        active.mkdir()
        (active / "MARK").write_text(f"NEW-{key}", encoding="utf-8")
        backup = tmp_path / f".bak-{key}"
        backup.mkdir()
        (backup / "MARK").write_text(f"OLD-{key}", encoding="utf-8")
        entries.append({"component": key, "active": str(active), "staging": str(tmp_path / f".stg-{key}"),
                        "backup": str(backup), "had_active": True})
    installer._txn_begin("core", entries)
    installer._txn_commit_decision("core", {}, NOW)    # the tier decision is durable

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    for key in ("one", "two"):
        assert (tmp_path / f".venv-{key}" / "MARK").read_text() == f"NEW-{key}"
        assert not (tmp_path / f".bak-{key}").exists()


def test_a_refused_component_aborts_the_tier_without_mutating_anything(tmp_path, monkeypatch):
    """Finding 2a: a refusal is a hard precheck — it must stop the tier BEFORE staging,
    not let its siblings install around it."""
    installer = _installer(tmp_path)
    blocked = _component(tmp_path, key="blocked", tier="core", service="observatory",
                         reqs="", venv_name=".venv-blocked")
    other = _component(tmp_path, key="other", tier="core", reqs="", venv_name=".venv-other")
    spec = installer.manager.specs["observatory"]
    monkeypatch.setattr(installer.manager, "state",
                        lambda s: {"state": "running", "healthy": True} if s is spec
                        else {"state": "stopped"})
    results = installer.install_tier([blocked, other], offline=True, now=NOW)
    actions = {r.key: r.action for r in results}
    assert actions["blocked"] == "refused"
    assert actions["other"] == "skipped"           # NOT installed around the refusal
    assert not other.venv.exists()
    assert installer.manifest.component("other") is None


def test_a_later_build_failure_leaves_shared_assets_exactly_as_they_were(tmp_path, monkeypatch):
    """Finding 2b: asset callbacks write to SHARED active paths, so they must not run
    until every component in the tier can build — and any change must be undone."""
    installer = _installer(tmp_path)
    shared = tmp_path / "active-model.bin"
    shared.write_text("original-model", encoding="utf-8")

    def writes_asset(inst, _python, _env, _offline):
        inst.asset_reserve_replace(shared)
        shared.write_text("new-model", encoding="utf-8")
        return [{"name": "m", "path": str(shared), "sha256": sha256_file(shared)}]

    one = _component(tmp_path, key="one", tier="core", reqs="", venv_name=".venv-one",
                     assets=writes_asset)
    two = _component(tmp_path, key="two", tier="core", venv_name=".venv-two",
                     reqs="definitely-not-a-real-package-assets==9.9.9\n")
    results = installer.install_tier([one, two], offline=True, now=NOW)
    actions = {r.key: r.action for r in results}
    assert actions["two"] == "failed" and actions["one"] == "skipped"
    assert shared.read_text() == "original-model"   # the operator's asset is untouched
    assert not one.venv.exists()


# --------------------------------------------------------------------------- #
# explicit-tier exit gate, durable asset undo, manifest in the commit (rework #7)
# --------------------------------------------------------------------------- #
def test_an_explicitly_requested_failing_tier_never_reports_success(tmp_path, monkeypatch):
    """Finding 2: core_ok was all(...) over a selection containing no core component —
    vacuously true — so a failed `install --tier voice` exited 0 while verify failed."""
    monkeypatch.setattr("suite_control.install.installation_checks", lambda tiers: [])
    installer = _installer(tmp_path)
    voice = _component(tmp_path, key="voice-x", tier="voice", venv_name=".venv-voice",
                       reqs="definitely-not-a-real-package-explicit==9.9.9\n")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [voice])
    result = installer.install(["voice"], offline=True, now=NOW)
    assert result.components[0].action == "failed"
    assert result.explicit is True
    assert result.core_ok is False and result.ok is False   # the exit gate must fail


def test_default_install_keeps_optional_tiers_best_effort(tmp_path, monkeypatch):
    """The flip side: with no --tier, optional tiers stay best-effort and core decides."""
    monkeypatch.setattr("suite_control.install.installation_checks", lambda tiers: [])
    installer = _installer(tmp_path)
    core = _component(tmp_path, key="core-x", tier="core", reqs="", venv_name=".venv-core")
    opt = _component(tmp_path, key="voice-x", tier="voice", venv_name=".venv-voice",
                     reqs="definitely-not-a-real-package-optional==9.9.9\n")
    monkeypatch.setattr(installer, "select", lambda tiers=None: [core, opt])
    result = installer.install(offline=True, now=NOW)      # no explicit tier
    assert result.explicit is False
    assert result.core_ok is True and result.ok is False   # core fine, optional failed


def _voice_tier_refused_by_this_hosts_preflight() -> bool:
    """True where the REAL platform prerequisite refuses the voice tier for the interpreter
    running this suite — today exactly Intel macOS on Python >= 3.14 (MAC-004). The CLI tests
    below run `suitectl.py` for real, so they cannot stub that gate the way the in-process
    tests above do; they branch on the same seam the installer asks instead."""
    from suite_control.platform import installation_checks
    return any(level == "error" for level, _ in installation_checks(["voice"]))


_VOICE_REFUSED_HERE = _voice_tier_refused_by_this_hosts_preflight()


@pytest.mark.skipif(
    _VOICE_REFUSED_HERE,
    reason="this host's preflight refuses the voice tier before the exit gate under test "
           "(Intel macOS + Python >= 3.14); that outcome is "
           "test_cli_install_of_a_tier_the_preflight_refuses_stages_nothing")
def test_cli_install_explicit_missing_tier_exits_nonzero(tmp_path):
    # A scratch sidecar port: otherwise a LIVE sidecar on the default port makes this
    # pass via an incidental refusal instead of the exit gate under test.
    out = _suitectl(tmp_path, "--sidecar-port", "19081",
                    "install", "--tier", "voice", "--offline")
    assert out.returncode == 1, out.stdout + out.stderr    # exactly: it was requested
    assert "SKIPPED" in out.stdout or "FAILED" in out.stdout


@pytest.mark.skipif(
    not _VOICE_REFUSED_HERE,
    reason="only where the platform prerequisite refuses the voice tier for this interpreter "
           "(Intel macOS + Python >= 3.14); elsewhere the install is attempted — "
           "test_cli_install_explicit_missing_tier_exits_nonzero")
def test_cli_install_of_a_tier_the_preflight_refuses_stages_nothing(tmp_path):
    """MAC-026: the same command on a host whose preflight refuses the tier. It must still
    exit 1 — but for the stated prerequisite, before anything is staged — not report a build
    it never attempted. (In a checkout with a `.suite-controller` the test above used to pass
    here only because `suitectl.py` re-executed itself on the controller's Python 3.13.)"""
    out = _suitectl(tmp_path, "--sidecar-port", "19081",
                    "install", "--tier", "voice", "--offline")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "preflight [error] Intel macOS voice requires Python 3.13" in out.stdout
    assert "ERROR: preflight failed — refusing to stage or mutate anything" in out.stdout
    assert "SKIPPED" not in out.stdout and "FAILED" not in out.stdout   # nothing was attempted
    assert not (tmp_path / "agent_observatory").exists()                # ...and nothing staged
    assert not list(tmp_path.rglob(".*.staging-*"))


_ASSET_KILL_CHILD = """
import os, sys
sys.path.insert(0, {repo!r})
from pathlib import Path
import suite_control.install as mod
from suite_control.config import load_config
cfg = load_config({root!r}, environ={{"PATH": os.environ.get("PATH", "")}})
inst = mod.Installer(cfg, output=lambda *a: None)
shared = Path({shared!r})
def writes_then_dies(installer, _py, _env, _off):
    installer.asset_reserve_replace(shared)   # journals intent, THEN displaces
    shared.write_text("PARTIAL-NEW-ASSET")
    os._exit(81)                       # SIGKILL/power-loss analogue mid-asset-write
comp = mod.Component("one", "core", None, Path({venv!r}), Path({reqs!r}), (),
                     assets=writes_then_dies)
inst.install_tier([comp], offline=True, now="t")
"""


def test_a_kill_during_an_asset_write_is_recovered_from_the_journal(tmp_path):
    """Finding 3: the undo ledger lived only in memory and the tier journal did not exist
    yet during phase 1b, so a SIGKILL mid-asset-write left a half-written shared model
    with no record. The asset journal must be durable and replayed."""
    installer = _installer(tmp_path)
    shared = tmp_path / "shared-model.bin"
    shared.write_text("ORIGINAL-ASSET", encoding="utf-8")
    reqs = tmp_path / "one-requirements.txt"
    reqs.write_text("", encoding="utf-8")

    child = subprocess.run(
        [sys.executable, "-c", _ASSET_KILL_CHILD.format(
            repo=str(Path(__file__).resolve().parents[1]), root=str(tmp_path),
            shared=str(shared), venv=str(tmp_path / ".venv-one"), reqs=str(reqs))],
        capture_output=True, text=True)
    assert child.returncode == 81, child.stderr[-400:]
    assert shared.read_text() == "PARTIAL-NEW-ASSET"       # the damage the kill left

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    assert shared.read_text() == "ORIGINAL-ASSET"          # restored from the journal
    assert not list((tmp_path / ".suite_install_logs").glob("assets.*.txn.json"))


def test_commit_decision_carries_the_manifest_so_recovery_can_finalise_it(tmp_path):
    """Finding 4: the durable decision covered envs but not the manifest, so a kill
    between the decision and the manifest write kept NEW envs, dropped OLD backups, and
    left the manifest not owning them — verify would skip their asset checks and
    manifest-driven uninstall could not remove them."""
    installer = _installer(tmp_path)
    active = tmp_path / ".venv-one"
    active.mkdir()
    (active / "MARK").write_text("NEW", encoding="utf-8")
    backup = tmp_path / ".bak-one"
    backup.mkdir()
    entry = {"component": "one", "active": str(active), "staging": str(tmp_path / ".stg-one"),
             "backup": str(backup), "had_active": True}
    installer._txn_begin("core", [entry])
    installer._txn_commit_decision("core", {"one": {
        "component": {"tier": "core", "venv_path": str(active), "assets": []}, "assets": {}}}, NOW)
    # death before _apply_manifest_entries

    fresh = Installer(installer.config, output=lambda *_: None)
    fresh.recover_interrupted()

    assert (active / "MARK").read_text() == "NEW"          # the committed env is kept
    assert not backup.exists()
    owned = Installer(installer.config, output=lambda *_: None).manifest.component("one")
    assert owned and owned["venv_path"] == str(active)     # manifest ownership reconstructed


# --------------------------------------------------------------------------- #
# Kokoro IS the guaranteed voice — it may not degrade (TTS-2, 2026-07-16)       #
# --------------------------------------------------------------------------- #
def test_kokoro_failure_now_sinks_the_tier_because_nothing_is_beneath_it(tmp_path, monkeypatch):
    """The inversion TTS-2 made, and the reason it is not a contradiction of card rule A3.

    A3 says every voice piece 'degrades with a clear message, and never blocks' — and while PIPER
    was the floor beneath kokoro, degrading was exactly right: the tier still had a guaranteed
    voice, so nothing was lost but quality. TTS-2 removed piper, so there is no floor. Degrading now
    would record a SUCCESSFUL voice install that cannot speak a word — the precise outcome the
    guaranteed-voice rule exists to prevent — and the runtime never downloads, so it could never
    repair itself later. The failure must therefore sink the tier, loudly, where the operator can
    still act on it.
    """
    import suite_control.assets as mod   # B6: patch the module that DEFINES these
    installer = _installer(tmp_path)
    monkeypatch.setattr(mod, "_warm_kokoro",
                        lambda *a, **k: (_ for _ in ()).throw(
                            mod.DownloadError("Kokoro warm failed: espeak data missing")))

    with pytest.raises(mod.DownloadError, match="espeak data missing"):
        mod._voice_assets(installer, Path("/unused"),
                          installer.install_env(offline=True), True)

    # ...and it is NOT quietly filed as a degradation the operator might scroll past
    assert "kokoro" not in installer._degradations, \
        "the guaranteed voice must fail the tier, not be recorded as a mere degradation"


def test_a_required_kokoro_asset_failure_still_fails_the_tier(tmp_path, monkeypatch):
    """The other half of A3, re-pointed by TTS-2: kokoro is guaranteed, so IT may not silently
    degrade. Nothing on disk + offline -> an honest OfflineError, never an empty voice install."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    with pytest.raises(OfflineError):
        mod._voice_assets(installer, Path("/unused"),
                          installer.install_env(offline=True), True)   # no assets on disk


@pytest.mark.skipif(os.environ.get("SUITE_INTEGRATION") != "1",
                    reason="clean-root voice install: needs network + several minutes; "
                           "run with SUITE_INTEGRATION=1")
def test_integration_clean_root_voice_install_succeeds(tmp_path):
    """The auditor's clean-root acceptance gate, preserved as an automated test.

    A throwaway suite root with copied voice source, no venv, no kokoro assets and an
    empty HF cache must install and verify the voice tier (P2 fresh core+voice
    acceptance). Kept opt-in because it downloads the model + voices.
    """
    repo = Path(__file__).resolve().parents[1]
    root = tmp_path / "clean-root"
    (root / "agent_observatory").mkdir(parents=True)
    subprocess.run(["rsync", "-a", "--exclude=.venv", "--exclude=models",
                    str(repo / "agent_observatory/voice") + "/",
                    str(root / "agent_observatory/voice") + "/"], check=True)
    install = subprocess.run(
        [sys.executable, str(repo / "suitectl.py"), "--root", str(root),
         "--sidecar-port", "19079", "install", "--tier", "voice"],
        capture_output=True, text=True, timeout=3600)
    assert install.returncode == 0, install.stdout[-3000:]
    verify = subprocess.run(
        [sys.executable, str(repo / "suitectl.py"), "--root", str(root),
         "--sidecar-port", "19079", "verify", "--tier", "voice"],
        capture_output=True, text=True, timeout=300)
    assert verify.returncode == 0, verify.stdout
    manifest = json.loads((root / ".suite_manifest.json").read_text())
    assets = manifest["components"]["voice"]["assets"]
    # the GUARANTEED voice's assets are what a clean voice tier must come up with
    assert "kokoro-onnx:kokoro-v1.0.onnx" in assets and "kokoro-onnx:voices-v1.0.bin" in assets


# --------------------------------------------------------------------------- #
# journal INTENT before every shared mutation (finding 1, rework #8)            #
# --------------------------------------------------------------------------- #
_QUARANTINE_KILL = """
import os, sys
sys.path.insert(0, {repo!r})
from pathlib import Path
import suite_control.install as mod
from suite_control.config import load_config
cfg = load_config({root!r}, environ={{"PATH": os.environ.get("PATH", "")}})
inst = mod.Installer(cfg, output=lambda *a: None)
inst._asset_journal_begin("voice")
real_move = mod._move
def killer(src, dst):
    real_move(src, dst)        # perform the REAL displacement ...
    os._exit({code})           # ... then die before anything else can be recorded
mod._move = killer
inst.asset_reserve_replace(Path({target!r}))
"""


def test_a_kill_the_instant_an_asset_is_displaced_is_still_recoverable(tmp_path):
    """The auditor's exact repro: `record(..., replaced=_quarantine(t))` evaluated the
    quarantine FIRST, so a kill between the move and the record lost the operator's
    asset with an empty journal. The intent must be durable BEFORE the move."""
    installer = _installer(tmp_path)
    target = tmp_path / "en_US-lessac-medium.onnx"
    target.write_text("ORIGINAL-VOICE", encoding="utf-8")

    child = subprocess.run(
        [sys.executable, "-c", _QUARANTINE_KILL.format(
            repo=str(Path(__file__).resolve().parents[1]), root=str(tmp_path),
            target=str(target), code=83)],
        capture_output=True, text=True)
    assert child.returncode == 83, child.stderr[-400:]
    assert not target.exists()                        # displaced, mid-transaction
    assert (tmp_path / "en_US-lessac-medium.onnx.corrupt").exists()

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    assert target.read_text() == "ORIGINAL-VOICE"     # restored from the durable journal
    assert not list((tmp_path / ".suite_install_logs").glob("assets.*.txn.json"))


def test_a_kill_mid_download_never_leaves_bytes_in_the_shared_path(tmp_path):
    """Downloads land in a transaction-owned staging path, so a kill mid-fetch cannot
    leave a half-written model in the shared active path at all."""
    installer = _installer(tmp_path)
    installer._asset_journal_begin("voice")
    target = tmp_path / "new-voice.onnx"
    staging = installer.asset_reserve_create(target)   # intent durable BEFORE any write
    staging.write_text("HALF-DOWNLOADED", encoding="utf-8")   # the kill lands here
    assert not target.exists()                        # shared path untouched, by design

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    assert not target.exists() and not staging.exists()


def test_a_kill_after_publish_removes_what_the_transaction_created(tmp_path):
    installer = _installer(tmp_path)
    installer._asset_journal_begin("voice")
    target = tmp_path / "new-voice.onnx"
    staging = installer.asset_reserve_create(target)
    staging.write_text("COMPLETE", encoding="utf-8")
    installer.asset_publish(staging, target)          # published, then the kill
    assert target.exists()

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    assert not target.exists()                        # we created it: undo removes it


def test_replace_undo_restores_the_original_even_after_new_bytes_landed(tmp_path):
    installer = _installer(tmp_path)
    installer._asset_journal_begin("voice")
    target = tmp_path / "voice.onnx"
    target.write_text("ORIGINAL", encoding="utf-8")
    installer.asset_reserve_replace(target)           # journalled, then displaced
    target.write_text("REFETCHED-NEW", encoding="utf-8")

    Installer(installer.config, output=lambda *_: None).recover_interrupted()

    assert target.read_text() == "ORIGINAL"           # exact prior state
    assert not (tmp_path / "voice.onnx.corrupt").exists()


# --------------------------------------------------------------------------- #
# an unjournallable commit is fatal (finding 2, rework #8)                      #
# --------------------------------------------------------------------------- #
def test_a_lost_tier_journal_rolls_the_tier_back_and_drops_no_backup(tmp_path, monkeypatch):
    """The auditor's repro: _txn_commit_decision returned silently when the journal was
    gone, and the caller dropped every backup as though the decision were durable — a
    non-transactional commit with no recovery."""
    installer = _installer(tmp_path)
    one = _component(tmp_path, key="one", tier="core", reqs="", venv_name=".venv-one")
    assert installer.install_component(one, offline=True, now=NOW).ok
    (one.venv / "SENTINEL").write_text("OLD", encoding="utf-8")

    real_commit = installer._txn_commit_decision

    def lose_the_journal(tier, entries, now):
        installer._txn_path(tier).unlink(missing_ok=True)     # journal vanishes
        return real_commit(tier, entries, now)

    monkeypatch.setattr(installer, "_txn_commit_decision", lose_the_journal)
    results = installer.install_tier([one], offline=True, now=NOW)

    assert [r.action for r in results] == ["rolled-back"]
    assert (one.venv / "SENTINEL").read_text() == "OLD"       # previous env survives
    assert list(tmp_path.glob("*.backup-*")) == []            # restored, not dropped


def test_an_unwritable_commit_journal_is_fatal(tmp_path, monkeypatch):
    """A write/fsync failure must raise, never be swallowed into a silent commit."""
    import suite_control.install as mod
    installer = _installer(tmp_path)
    installer._txn_begin("core", [{"component": "one", "active": str(tmp_path / "a"),
                                   "staging": str(tmp_path / "s"),
                                   "backup": str(tmp_path / "b"), "had_active": True}])

    def boom(_path, _payload):
        raise OSError("disk full")

    monkeypatch.setattr(mod, "_journal_write", boom)
    with pytest.raises(mod.JournalError):
        installer._txn_commit_decision("core", {}, NOW)


# --------------------------------------------------------------------------- #
# P2.1 durability hardening (post-merge follow-up card)                        #
# --------------------------------------------------------------------------- #
def test_the_durability_probe_is_shared_not_duplicated():
    """P2.1 gate: one platform probe in durability.py; install and manifest must use
    the SAME helper, never re-derive their own idea of what the host supports."""
    import suite_control.durability as dur
    import suite_control.install as inst
    import suite_control.manifest as man
    assert inst.fsync_parent_dir is dur.fsync_parent_dir
    assert man.fsync_parent_dir is dur.fsync_parent_dir
    assert not hasattr(inst, "_DIR_FSYNC_SUPPORTED")   # the old private copy is gone


def test_manifest_save_matches_the_journal_durability_bar(tmp_path, monkeypatch):
    """P2.1 item 1: save() must fsync the temp file BEFORE the rename and the parent
    directory after it — os.replace alone loses the bytes (or the rename) on power
    failure, and the manifest is what uninstall/repair trust."""
    import suite_control.manifest as mod
    manifest = mod.Manifest.load(tmp_path)
    manifest.record_component("one", {"venv_path": str(tmp_path / ".venv-one")})

    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def spy_fsync(fd):
        events.append("file-fsync")
        return real_fsync(fd)

    def spy_replace(src, dst):
        events.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr(mod.os, "fsync", spy_fsync)
    monkeypatch.setattr(mod.os, "replace", spy_replace)
    monkeypatch.setattr(mod, "fsync_parent_dir", lambda path: events.append("dir-fsync"))

    manifest.save(now=NOW)

    assert events == ["file-fsync", "replace", "dir-fsync"]
    written = json.loads(manifest.path.read_text(encoding="utf-8"))
    assert written["components"]["one"]["venv_path"] == str(tmp_path / ".venv-one")


def test_a_manifest_write_failure_leaves_the_old_manifest_complete(tmp_path, monkeypatch):
    """P2.1 item 1: a failure before the rename (the kill-mid-write window) must leave
    the previous manifest byte-identical and clean up the temp — never a truncated
    source of truth that orphans owned envs."""
    import suite_control.manifest as mod
    manifest = mod.Manifest.load(tmp_path)
    manifest.record_component("one", {"venv_path": "x"})
    manifest.save(now=NOW)
    before = manifest.path.read_text(encoding="utf-8")

    manifest.record_component("two", {"venv_path": "y"})

    def die_before_durable(fd):
        raise OSError("simulated kill before the bytes were proven durable")

    monkeypatch.setattr(mod.os, "fsync", die_before_durable)
    with pytest.raises(OSError):
        manifest.save(now=NOW)

    assert manifest.path.read_text(encoding="utf-8") == before   # old manifest intact
    assert json.loads(before)["components"]["one"]               # ... and complete
    assert not list(tmp_path.glob("*.tmp"))                      # no temp litter


def test_a_rename_durability_failure_still_leaves_a_complete_manifest(tmp_path, monkeypatch):
    """P2.1 item 1, other side of the window: if the parent-dir fsync fails AFTER the
    replace, the error surfaces but the file on disk is the complete NEW manifest —
    either edge of the window holds a whole document, never a torn one."""
    import suite_control.manifest as mod
    manifest = mod.Manifest.load(tmp_path)
    manifest.record_component("one", {"venv_path": "x"})

    def unproven_rename(path):
        raise OSError("simulated power loss before the rename was proven")

    monkeypatch.setattr(mod, "fsync_parent_dir", unproven_rename)
    with pytest.raises(OSError):
        manifest.save(now=NOW)

    written = json.loads(manifest.path.read_text(encoding="utf-8"))
    assert written["components"]["one"]["venv_path"] == "x"


def test_recovery_survives_a_manifest_write_failure_and_retries_next_run(tmp_path, monkeypatch):
    """P2.1 item 2: an OSError while re-applying the committed manifest must never
    crash the operator's next command (recovery is otherwise careful not to raise);
    the tier journal is KEPT so the following invocation completes the commit."""
    from suite_control.manifest import Manifest
    installer = _installer(tmp_path)
    active = tmp_path / ".venv-one"
    active.mkdir()
    entry = {"component": "one", "active": str(active), "staging": str(tmp_path / ".stg-one"),
             "backup": str(tmp_path / ".bak-one"), "had_active": True}
    installer._txn_begin("core", [entry])
    installer._txn_commit_decision("core", {"one": {
        "component": {"tier": "core", "venv_path": str(active), "assets": []}, "assets": {}}}, NOW)
    # death before _apply_manifest_entries; the next run's manifest write ALSO fails

    def read_only_disk(self, *, now):
        raise OSError("read-only file system")

    monkeypatch.setattr(Manifest, "save", read_only_disk)
    fresh = Installer(installer.config, output=lambda *_: None)
    actions = fresh.recover_interrupted()                        # must NOT raise
    assert any("WARN: could not re-apply the committed manifest" in a for a in actions)
    assert fresh._txn_path("core").exists()                      # kept for the retry

    monkeypatch.undo()                                           # disk is writable again
    healed = Installer(installer.config, output=lambda *_: None)
    healed.recover_interrupted()
    assert not healed._txn_path("core").exists()                 # commit finished
    owned = Installer(installer.config, output=lambda *_: None).manifest.component("one")
    assert owned and owned["venv_path"] == str(active)           # ownership reconstructed


class _StubResponse:
    """A canned HTTP response for download_file's opener seam."""

    def __init__(self, body: bytes, *, status=200, content_length=None):
        self._body = body
        self.status = status
        self.headers = {"Content-Length":
                        str(len(body) if content_length is None else content_length)}
        self._pos = 0

    def read(self, chunk):
        out = self._body[self._pos:self._pos + chunk]
        self._pos += len(out)
        return out

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_a_truncated_checksumless_stream_is_never_promoted(tmp_path):
    """P2.1 item 3: on a checksumless fetch (sha256=None, e.g. a direct
    fetch) Content-Length is the only integrity signal — a server that closes the
    stream early must produce a retryable failure, never a promoted truncated file."""
    def always_short(url, *, offset, timeout):
        return _StubResponse(b"ABC", content_length=6)           # promises 6, sends 3

    dest = tmp_path / "asset.bin"
    with pytest.raises(DownloadError, match="length mismatch"):
        download_file("http://example.invalid/asset.bin", dest, sha256=None,
                      opener=always_short, retries=2, backoff=0)
    assert not dest.exists()


def test_a_short_read_is_retried_and_resumes_from_the_kept_partial(tmp_path):
    """P2.1 item 3: the short read is a RETRYABLE failure and the partial is kept, so
    the next attempt resumes with a Range instead of starting over."""
    offsets: list[int] = []

    def flaky(url, *, offset, timeout):
        offsets.append(offset)
        if len(offsets) == 1:
            return _StubResponse(b"ABC", content_length=6)       # dies at 3 of 6
        return _StubResponse(b"DEF"[:6 - offset], status=206, content_length=6 - offset)

    dest = tmp_path / "asset.bin"
    out = download_file("http://example.invalid/asset.bin", dest, sha256=None,
                        opener=flaky, retries=3, backoff=0)
    assert out == dest
    assert dest.read_bytes() == b"ABCDEF"
    assert offsets == [0, 3]                                     # resumed, not restarted


def test_a_checksum_valid_download_is_promoted_despite_a_wrong_content_length(tmp_path):
    """Rework #1: the length guard applies to CHECKSUMLESS fetches only — a published
    SHA-256 is the stronger authority, so a server whose Content-Length header lies
    must not veto a payload the checksum proves complete."""
    import hashlib
    body = b"ABC"

    def lying_header(url, *, offset, timeout):
        return _StubResponse(body, content_length=6)     # header promises 6, body is 3

    dest = tmp_path / "asset.bin"
    out = download_file("http://example.invalid/asset.bin", dest,
                        sha256=hashlib.sha256(body).hexdigest(),
                        opener=lying_header, retries=1, backoff=0)
    assert out == dest
    assert dest.read_bytes() == body                     # checksum governed: promoted
