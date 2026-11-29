"""HA-T-S-D — the LEAN briefing for the jailed `local` soldier (SANDBOX_PLAN §D / §4.1).

Small models DROWN in the full smart-model protocol, and the standard brief points at the host
`crew.workspace` path that does NOT exist inside the jail (only `/workspace` does). §D adds a
compact, `/workspace`-addressed brief selected by the REAL §4.1 runtime threading — and §4.1's
contract is that claude/codex are BYTE-FOR-BYTE unaffected by the refactor.

This test proves three things with NO mocks of the jail/render:
  (a) DETERMINISTIC render — the local brief is materially shorter, `/workspace`-addressed, has
      the in-jail crew command, and contains NO `/home/...`; the claude/codex brief is byte-for-byte
      identical to the pre-change `render_briefing` (re-asserts the HA-S-B pinning through §4.1) and
      an unknown/empty runtime fails-OPEN to that same standard brief.
  (b) FOLLOWABLE IN-JAIL — in a REAL bwrap jail with the crew bin+state bound (§4.2), the in-jail
      `{cmd} join` the lean brief tells the soldier to run actually resolves and lands in the crew
      log on the host. The lean brief is a real, runnable instruction, not just shorter prose.
  (c) REAL SMALL MODEL (gated on a live :8090) — a served model handed ONLY the lean brief inside
      the jail completes the join handshake: it runs `{cmd} join` and logs. Skips loudly if :8090
      is down. Proves a small model can FOLLOW the lean brief end-to-end.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest

from observatory import config
import crew.manifest as manifest
from crew import arena
from crew.models import CrewState, CrewMember


# --- shared fixtures / helpers -------------------------------------------------------------

def _crew(*, co_runtime: str) -> CrewState:
    """A 3-role crew (SU/CO/AU) with the CO on `co_runtime`; SU/AU are claude."""
    members = {
        "SU": CrewMember(role="SU", pane_id="p0", name="leadbot", runtime="claude"),
        "CO": CrewMember(role="CO", pane_id="p1", name="codebot", runtime=co_runtime),
        "AU": CrewMember(role="AU", pane_id="p2", name="auditbot", runtime="claude"),
    }
    return CrewState(
        crew_id="ha_s_d", engine="B", preset="S5", goal="Create hello.txt with the word hi.",
        order=["SU", "CO", "AU"], members=members, workspace=str(Path.home() / "crew_runs" / "ha_s_d" / "ws"))


def _load_old_roles():
    """Load the PRE-CHANGE `crew/roles.py` (from git HEAD) as a standalone module, so we can
    assert the new standard branch is byte-identical to it."""
    src = subprocess.run(
        ["git", "show", "HEAD:agent_observatory/crew/roles.py"],
        capture_output=True, text=True,
        cwd=str(config.SUITE_ROOT),
     encoding="utf-8").stdout
    if "render_briefing" not in src:
        pytest.skip("could not load pre-change roles.py from git HEAD for the parity golden")
    spec = importlib.util.spec_from_loader("crew.roles_pre_ha_s_d", loader=None)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["crew.roles_pre_ha_s_d"] = mod
    exec(compile(src, "roles_old.py", "exec"), mod.__dict__)
    return mod


# ---- (a) DETERMINISTIC render: lean is short + /workspace; standard is byte-identical ------

def test_ha_s_d_lean_brief_is_short_and_workspace_addressed():
    from crew import roles
    crew = _crew(co_runtime="local")
    lean = roles.render_briefing("CO", crew, str(Path.home() / "crew_runs" / "ha_s_d"), runtime="local")
    std = roles.render_briefing("SU", crew, str(Path.home() / "crew_runs" / "ha_s_d"), runtime="claude")

    # materially shorter — the §D acceptance bar is ≤ ~40% the bytes of the standard brief
    assert len(lean) <= 0.40 * len(std), (
        f"lean brief is not materially shorter: {len(lean)} vs {len(std)} "
        f"({len(lean) / len(std):.0%})")
    # addressed to the in-jail /workspace, with the in-jail crew command
    assert "/workspace" in lean
    assert "/workspace/.crew/bin/coder" in lean, "lean brief lacks the in-jail crew command"
    # the goal is still present (a lean brief still tells the soldier WHAT to build)
    assert crew.goal in lean
    # NO host path leaks into the jail brief — the jail has no /home
    assert "/home" not in lean, f"lean brief leaks a host path:\n{lean}"


def test_ha_s_d_lean_gate_role_keeps_verdict():
    """A lean GATE role (AU) still gets the `verdict` command + the PASS-ends-the-crew note —
    dropping the long protocol must NOT drop the completeness discipline."""
    from crew import roles
    crew = _crew(co_runtime="local")
    crew.members["AU"].runtime = "local"
    lean_au = roles.render_briefing("AU", crew, str(Path.home() / "crew_runs" / "ha_s_d"), runtime="local")
    assert "/workspace/.crew/bin/auditor verdict" in lean_au
    assert "PASS" in lean_au and "ENDS the crew" in lean_au


@pytest.mark.parametrize("runtime", ["claude", "codex", "", "mystery-runtime"])
def test_ha_s_d_standard_brief_byte_identical_through_refactor(runtime):
    """§4.1 contract: claude/codex (and any runtime NOT briefed lean — fail-OPEN) render the
    EXACT pre-change `render_briefing` body. Re-asserts HA-S-B's briefing pinning through the
    new signature. Exercises the operator-custom-briefing path too (the heaviest branch)."""
    from crew import roles
    old = _load_old_roles()
    crew = _crew(co_runtime="claude")
    # operator custom brief on the coder + gate roles → exercise every standard sub-branch
    crew.members["CO"].briefing = "Operator: implement carefully, no shortcuts."
    cd = str(Path.home() / "crew_runs" / "ha_s_d")
    for code in crew.order:
        old_out = old.render_briefing(code, crew, cd)
        new_out = roles.render_briefing(code, crew, cd, runtime=runtime)
        assert new_out == old_out, (
            f"standard brief for {code} (runtime={runtime!r}) diverged from pre-change body")


def test_ha_s_d_bootstrap_pointer_standard_unchanged_lean_workspace():
    """`bootstrap_pointer` is byte-identical for claude, and for a lean/local member it points at
    `/workspace` (NOT the host workspace) and never `cd`s to a host path.

    Byte-identical APART FROM the one sentence lazy spawn added on purpose: a role's pane now opens
    because its turn has come, so its bootstrap says so and the engine sends no separate turn prompt.
    `carries_turn=False` (an engine-B teammate, whose task arrives in the directive) is the original
    pointer verbatim — that is what the parity golden below pins."""
    from crew import roles
    old = _load_old_roles()
    cd = str(Path.home() / "crew_runs" / "ha_s_d")

    crew_std = _crew(co_runtime="claude")
    for ai in (True, False):
        assert roles.bootstrap_pointer("CO", crew_std, cd, is_ai=ai) == \
            old.bootstrap_pointer("CO", crew_std, cd, is_ai=ai)
    # The ONE deliberate difference lazy spawn introduced, pinned directly (the golden above is
    # relative to git HEAD, so it cannot pin a change that is already committed): a pane opens
    # because its role's turn has come, so an AI agent's bootstrap says so and the engine sends no
    # separate turn prompt. A shell pane's bootstrap is a literal command line — never a carrier.
    # An engine-B teammate opts out: its task lives in the directive that follows.
    ai_ptr = roles.bootstrap_pointer("CO", crew_std, cd, is_ai=True)
    assert ai_ptr.endswith(roles._TURN_CARRY)
    assert ai_ptr == roles.bootstrap_pointer(
        "CO", crew_std, cd, is_ai=True, carries_turn=False) + " " + roles._TURN_CARRY
    assert roles._TURN_CARRY not in roles.bootstrap_pointer("CO", crew_std, cd, is_ai=False)

    crew_lean = _crew(co_runtime="local")
    for ai in (True, False):
        ptr = roles.bootstrap_pointer("CO", crew_lean, cd, is_ai=ai)
        assert "/workspace/.crew/bin/coder join" in ptr
        assert "/home" not in ptr, f"lean bootstrap leaks a host path: {ptr}"
        assert 'cd "' not in ptr, f"lean bootstrap cd's to a host path: {ptr}"


# ---- (b) FOLLOWABLE IN-JAIL: the lean brief's `{cmd} join` resolves in a REAL jail ---------

@pytest.fixture()
def jailed_crew(tmp_path, monkeypatch):
    """A real crew (with a `local` CO) materialized on disk + a real arena box, plus the crew
    bin/state bound into a real bwrap jail (§4.2). Yields (crew, crew_dir, box)."""
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "ARENA_RUNS_DIR",
                        (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve())
    crew = _crew(co_runtime="local")
    cd = manifest.crew_dir(crew.crew_id)
    cd.mkdir(parents=True, exist_ok=True)
    manifest.init_crew(crew)                     # writes log.md, crew.md, bin/, lean briefing
    box = arena.prepare_box(crew.crew_id, None)
    return crew, cd, box


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="DEGRADED: need bwrap for the real jail")
def test_ha_s_d_lean_brief_command_runs_in_jail(jailed_crew):
    """The lean brief tells the local CO to run `/workspace/.crew/bin/coder join`. In a REAL jail
    with the crew bin (ro) + state (rw) bound (§4.2), that command resolves and the join lands in
    the crew log on the HOST — i.e. the lean brief is a runnable instruction, not just shorter."""
    crew, cd, box = jailed_crew
    from crew import roles
    lean = (cd / "briefing_coder.md").read_text(encoding="utf-8")
    assert lean == roles.render_briefing("CO", crew, str(cd), runtime="local"), \
        "the on-disk briefing is not the lean brief — manifest did not thread the runtime"
    join_cmd = "/workspace/.crew/bin/coder"
    assert join_cmd in lean

    inner = ["/bin/bash", "-c", f"{join_cmd} join && echo JOIN_RC:$?"]
    argv = arena.bwrap_argv(inner, box, crew_bin_dir=str(cd / "bin"),
                            crew_state_dir=str(cd), unshare_net=True)
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "JOIN_RC:0" in cp.stdout, f"in-jail join failed: {cp.stdout}\n{cp.stderr[-400:]}"
    # the join wrote through the rw state bind to the host crew log
    log = (cd / "log.md").read_text(encoding="utf-8")
    assert "(coder): joined, ready." in log, f"in-jail join did not reach the host log:\n{log}"


# ---- (c) REAL SMALL MODEL: a served model follows the lean brief + completes the handshake --

def _http_ok(url, timeout=2) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


@pytest.mark.skipif(
    shutil.which("bwrap") is None or shutil.which("socat") is None,
    reason="DEGRADED: need bwrap + socat for the real small-model handshake",
)
def test_ha_s_d_small_model_follows_lean_brief(jailed_crew):
    """REAL model: hand a served small model ONLY the lean brief + a trivial goal inside the jail
    and assert it completes the join handshake — runs `{cmd} join` (via the bound /workspace/.crew
    bin+state) and logs in /workspace. Proves the lean brief is FOLLOWABLE by a small model.
    Gated on a live :8090; skips loudly if the model server is down."""
    if not _http_ok("http://127.0.0.1:8090/v1/models"):
        pytest.skip("DEGRADED: :8090 model server is DOWN — start it for the real lean-brief proof")
    crew, cd, box = jailed_crew
    wavefront = config.CREW_RUNTIMES["local"][0]
    lean = (cd / "briefing_coder.md").read_text(encoding="utf-8")

    model_sock, bridge = arena.prepare_jail_net(crew.crew_id)
    try:
        # The lean brief IS the instruction: tell the soldier to read+follow it, then do the goal.
        goal = (f"Read your briefing below and FOLLOW IT — run the join command it gives you, then "
                f"create hello.txt in /workspace containing the word hi.\n\n--- BRIEFING ---\n{lean}")
        joined = False
        for _attempt in range(3):
            argv = arena.bwrap_argv(
                [wavefront, "--headless", "--yes", goal], box,
                crew_bin_dir=str(cd / "bin"), crew_state_dir=str(cd),
                model_sock=model_sock, unshare_net=True)
            subprocess.run(argv, capture_output=True, text=True, timeout=400, encoding="utf-8")
            log = (cd / "log.md").read_text(encoding="utf-8")
            if "(coder): joined, ready." in log:
                joined = True
                break
        log = (cd / "log.md").read_text(encoding="utf-8")
        assert joined, (
            "small model did not complete the join handshake under the lean brief in 3 attempts:\n"
            + log[-600:])
    finally:
        bridge.terminate()
