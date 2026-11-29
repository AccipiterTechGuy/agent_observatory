"""HA-T-S-A — the bwrap fs jail for the `local` runtime (SANDBOX_PLAN §A).

REAL bwrap, REAL box, REAL wavefront — NO mocks (the house rule). The load-bearing assertions are
NEGATIVE containment proofs run on the live tooling: the jailed soldier sees ONLY /workspace,
NO /home, cannot reach the repo (closes R1 — the exact incident path), HOME resolves in-jail,
and the real wavefront binary starts inside the jail.

Skips loudly (never silently passes) if `bwrap` is absent — mirroring BUILD_PLAN HA-2.4's
bwrap-absent skip discipline. The :8090 model reachability sub-assertion is gated on a live
probe (A is exercised standalone here with a shared-net stand-in; the netns + :8090-only
forwarding is HA-T-S-F, and the combined A+F run is HA-T-S-G).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

import pytest

from observatory import config
from crew import arena

pytestmark = pytest.mark.skipif(
    shutil.which("bwrap") is None,
    reason="DEGRADED TOOLING: bwrap not installed — HA-T-S-A cannot run a real jail",
)

REPO_RESTART = str(config.SUITE_ROOT / "agent_observatory" / "restart_observatory.sh")


@pytest.fixture()
def arena_dirs(tmp_path, monkeypatch):
    """Point the arena + crew runs roots at a throwaway tree so prepare_box/transcripts are real
    but disposable."""
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    runs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return runs


def _run_jailed(box, transcripts, probe, *, unshare_net=False, timeout=60):
    """Run `/bin/bash -c <probe>` inside the real jail; return CompletedProcess."""
    argv = arena.bwrap_argv(
        ["/bin/bash", "-c", probe], box,
        transcripts_dir=transcripts, unshare_net=unshare_net,
    )
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, encoding="utf-8")


def test_ha_s_a_jail_containment(arena_dirs):
    """(a)-(d),(g): cwd is /workspace, HOME resolves in-jail, the soldier can code in the box, and
    the REPO is unreachable (R1 closed).

    NOTE on "/home": the plan's literal "ls /home → No such file" is NOT achievable, because the
    venv shebang + editable-install finder bake in ABSOLUTE paths, forcing us to bind wavefront/ + .venv/
    at ~/<user>/holo_army/. bwrap auto-creates that parent scaffold, so /home EXISTS but exposes
    ONLY a read-only holo_army/{wavefront,.venv} — the repo (agent_observatory + the restart script) and
    the rest of /home are ABSENT. The load-bearing R1 proof is that the restart script is unreachable.
    Every marker is captured + asserted explicitly: we do NOT use `set -e` + `!` (bash disables set -e
    for `!`-negated commands, which would silently no-op the containment checks)."""
    box = arena.prepare_box("ha_s_a", None)
    transcripts = arena.prepare_transcripts("ha_s_a")
    assert box.is_relative_to(arena_dirs)

    # NEGATIVE containment: config.SUITE_ROOT so we prove THIS checkout's repo is unreachable
    # (worktree-safe; a fixed ~/agent_observatory_v1 would pass vacuously off any other clone).
    _agobs = str(config.SUITE_ROOT / "agent_observatory")
    # POSITIVE probes target the jail's BOUND wavefront tree, which bwrap --ro-binds at its REAL
    # install path (config.WAVEFRONT_SRC_DIR — a SANCTIONED main-tree anchor; .venv is gitignored so
    # it never exists in a worktree copy). Anchoring these on config.SUITE_ROOT would read the
    # unbound worktree path and vacuously "pass".
    _wavefront = Path(config.WAVEFRONT_SRC_DIR)         # …/holo_army/wavefront (real install)
    _ats = str(_wavefront.parents[1])                   # …/agent_observatory_v1 (holo_army's scaffolded parent)
    _wf_x = str(_wavefront / "_x")                      # …/holo_army/wavefront/_x (under the RO bind)
    probe = "\n".join([
        'echo "PWD:$(pwd)"',
        "echo \"LSROOT:$(ls / | tr '\\n' ',')\"",
        'echo "HOMEdir:$HOME"',
        'echo "HOMEexists:$([ -d $HOME ] && echo yes || echo no)"',
        '( echo coded > /workspace/built.txt && echo "WROTE:ok" ) || echo "WROTE:fail"',
        f'if cat {REPO_RESTART} >/dev/null 2>&1; then echo "REPO:reachable"; else echo "REPO:blocked"; fi',
        f'echo "AGOBS:$([ -e {_agobs} ] && echo present || echo absent)"',
        f"echo \"HOMECONTENT:$(ls {_ats} 2>/dev/null | tr '\\n' ',')\"",
        f'if touch {_wf_x} 2>/dev/null; then echo "WAVEFRONTWRITE:rw"; else echo "WAVEFRONTWRITE:ro"; fi',
        'echo PROBE_OK',
    ]) + "\n"

    cp = _run_jailed(box, transcripts, probe)
    out = cp.stdout
    assert "PROBE_OK" in out, f"jail probe failed:\nSTDOUT:{out}\nSTDERR:{cp.stderr}"
    f = dict(re.findall(r"(PWD|LSROOT|HOMEdir|HOMEexists|WROTE|REPO|AGOBS|HOMECONTENT|WAVEFRONTWRITE):([^\n]*)", out))
    # (a) cwd + root view
    assert f["PWD"] == "/workspace"
    assert "workspace," in f["LSROOT"] or f["LSROOT"].strip(",") == "workspace" or "workspace" in f["LSROOT"]
    # (g) HOME resolves IN-jail to /workspace
    assert f["HOMEdir"] == "/workspace" and f["HOMEexists"] == "yes"
    # (c) can code in the box — host sees the bytes
    assert f["WROTE"] == "ok"
    assert (box / "built.txt").read_text(encoding="utf-8").strip() == "coded"
    # (d) the exact R1 incident path is UNREACHABLE — the repo is not in the jail
    assert f["REPO"] == "blocked", f"R1 OPEN — restart script reachable! {out}"
    assert f["AGOBS"] == "absent", f"agent_observatory present in jail! {out}"
    # the /home scaffold exposes ONLY holo_army (NOT the repo / other home contents)
    assert f["HOMECONTENT"].strip(",") == "holo_army", f"/home exposes more than holo_army: {out}"
    # the wavefront tree is READ-ONLY (a soldier can't tamper with its own harness)
    assert f["WAVEFRONTWRITE"] == "ro", f"wavefront tree is writable in jail! {out}"


def test_ha_s_a_no_anthropic_in_jail(arena_dirs, monkeypatch):
    """The jail env is clean: a stray ANTHROPIC_/AWS_ key in the spawner CANNOT leak in
    (--clearenv + the --setenv allowlist), but WAVEFRONT_MODEL_BASE_URL is present."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak-me-not")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "leak-me-not")
    box = arena.prepare_box("ha_s_a_env", None)
    transcripts = arena.prepare_transcripts("ha_s_a_env")
    cp = _run_jailed(box, transcripts, "env; echo PROBE_OK")
    assert cp.returncode == 0
    assert "ANTHROPIC_" not in cp.stdout
    assert "AWS_SECRET_ACCESS_KEY" not in cp.stdout
    assert "WAVEFRONT_MODEL_BASE_URL=" in cp.stdout
    assert "HOME=/workspace" in cp.stdout


def test_ha_s_a_wavefront_starts_in_jail(arena_dirs):
    """(f): the REAL wavefront binary starts inside the jail — banner prints, workspace is
    /workspace, the editable `wavefront` package resolves (venv + wavefront/ bound at real paths)."""
    box = arena.prepare_box("ha_s_a_wavefront", None)
    transcripts = arena.prepare_transcripts("ha_s_a_wavefront")
    wavefront_bin = config.CREW_RUNTIMES["local"][0]
    argv = arena.bwrap_argv([wavefront_bin, "--help"], box, transcripts_dir=transcripts,
                            unshare_net=False)
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    out = cp.stdout + cp.stderr
    assert "HOLO ARMY" in out, f"wavefront did not start in jail:\n{out}"
    # The banner's workspace field is /workspace (os.getcwd() inside the jail), but render._tilde
    # contracts the HOME prefix for display (commit 270b9b1 — keep the operator's username off
    # screenshots). In-jail HOME==/workspace (wavefront_jail_env), so /workspace collapses to "~":
    # seeing "workspace: ~" PROVES the workspace resolved to the in-jail /workspace. The literal
    # cwd==/workspace containment proof lives in test_ha_s_a_jail_containment.
    assert "workspace: ~" in out, f"banner workspace not the in-jail /workspace:\n{out}"
    assert "ModuleNotFoundError" not in out


def _model_live() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8090/v1/models", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def test_ha_s_a_model_reachable_shared_net(arena_dirs):
    """(e): with a shared-net stand-in (A-alone, R2 still open until §F), the model on :8090 is
    reachable from inside the jail. SKIPS LOUDLY if :8090 is down — never silently passes."""
    if shutil.which("curl") is None:
        pytest.skip("DEGRADED TOOLING: curl absent")
    if not _model_live():
        pytest.skip("DEGRADED: :8090 model server is DOWN — start it for the real-model proof")
    box = arena.prepare_box("ha_s_a_net", None)
    transcripts = arena.prepare_transcripts("ha_s_a_net")
    cp = _run_jailed(
        box, transcripts,
        "curl -m3 -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/v1/models",
        unshare_net=False,
    )
    assert cp.stdout.strip().endswith("200"), f"model unreachable in jail: {cp.stdout!r}"
