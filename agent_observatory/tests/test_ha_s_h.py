"""HA-T-S-H — env / regression-surface pin + orphan reaping (SANDBOX_PLAN §H) — THE PIN.

The local jail branch shares exactly ONE thing with the claude/codex path: the spawn-env
helper `actions._agent_env()`. This pins that shared surface so a future edit can neither
(a) silently mutate the env the claude/codex panes inherit, nor (b) leak an inherited
ANTHROPIC_*/AWS_* secret into the jail, nor (c) break the guarantee that killing the
PTY-owning parent reaps the whole jailed subtree.

REAL OVER MOCKED (house rule): the no-leak proof runs `env` inside a REAL bwrap jail, and
the reaping proof spawns a REAL jail under a REAL `pty.fork()` parent — the EXACT model ptyd
uses (`pty_terminal/ptyd/session.py:125` forks a child that execs the spawn argv and owns the
PTY) — then kills that parent and asserts `--die-with-parent` took the whole tree with it.
Only the (a)/(b)-dict-identity goldens are pure-Python (they snapshot `os.environ`, so they
MUST be captured in ONE process to be sound). The jail/reaping halves skip LOUDLY if bwrap is
absent — never silently pass.

Mutate `_agent_env()` and (a) goes red; widen the strip/allowlist wrong and (b) goes red;
drop `--die-with-parent` (or change WHO the parent is) and (c) goes red.
"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
import uuid

import pytest

from observatory import actions, config

needs_bwrap = pytest.mark.skipif(
    shutil.which("bwrap") is None,
    reason="DEGRADED TOOLING: bwrap not installed — HA-T-S-H jail/reaping halves need a real jail",
)


# ===========================================================================
# (a) `_agent_env()` is byte-identical before AND after exercising the local
#     branch, AND the claude/codex SPAWN env is byte-identical — captured in
#     ONE process (the golden is only sound when it snapshots one os.environ).
# ===========================================================================

def test_ha_s_h_agent_env_unchanged_across_local_branch(tmp_path, monkeypatch):
    """The shared regression surface (`_agent_env()`) is NOT perturbed by importing or
    exercising the wavefront-jail branch — captured before/after in a SINGLE process."""
    # GOLDEN: snapshot the shared helper BEFORE the local branch is touched at all.
    before = actions._agent_env()

    # Exercise the WHOLE local branch in-process: import the jail module, build its env, and
    # drive the real jailed spawn-argv assembly (transport mocked — we are pinning ENV, not
    # spawning). If any of this mutated os.environ or the shared helper, `after` would differ.
    from crew import arena
    _ = arena.wavefront_jail_env()
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("ha_s_h_env", None)

    captured = {}

    def fake_spawn(argv, cwd, env=None, label=None, cols=120, rows=34):
        captured[label] = dict(env or {})
        return {"id": f"fake-{label}"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", fake_spawn)
    # local (jailed) spawn — the branch that touches the most machinery.
    assert actions.spawn_crew_agent("local", "/wt", box=str(box), crew_id="ha_s_h_env")["ok"]
    # claude + codex (the UNCHANGED path) — capture their spawn env too.
    assert actions.spawn_crew_agent("claude", "/wt")["ok"]
    assert actions.spawn_crew_agent("codex", "/wt")["ok"]

    # AFTER: the shared helper is byte-identical to the pre-branch golden.
    after = actions._agent_env()
    assert after == before, "exercising the local branch MUTATED the shared _agent_env() surface"

    # The claude/codex panes spawn with EXACTLY `_agent_env()` — byte-identical, no key added,
    # none dropped, none changed (this is the real regression surface the jail shares).
    assert captured["claude"] == before, "claude spawn env diverged from _agent_env()"
    assert captured["codex"] == before, "codex spawn env diverged from _agent_env()"
    assert captured["claude"] == captured["codex"], "claude/codex spawn env are not identical"


# ===========================================================================
# (b) the jail env is an INDEPENDENT literal dict that STRIPS every ANTHROPIC_*
#     /AWS_* — mutating it does NOT touch `_agent_env()` (the claude surface).
# ===========================================================================

def test_ha_s_h_jail_env_is_independent_dict(monkeypatch):
    """`wavefront_jail_env()` is a fresh literal dict (NOT a mutation of `_agent_env()`'s shared
    output): a different object, and mutating it leaves `_agent_env()` untouched."""
    from crew import arena
    # Secrets the claude path legitimately KEEPS but the jail must DROP. The jail env is an
    # ALLOWLIST, so this covers not just ANTHROPIC_*/AWS_* but ANY unnamed host secret — the
    # denylist it replaced leaked exactly these (KIMI_API_KEY shipped into a real jail).
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak-me-not")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "leak-me-not")
    monkeypatch.setenv("KIMI_API_KEY", "leak-me-not-kimi")
    monkeypatch.setenv("GITHUB_TOKEN", "leak-me-not-gh")
    monkeypatch.setenv("SOME_OTHER_API_KEY", "leak-me-not-other")

    shared = actions._agent_env()
    jail = arena.wavefront_jail_env()
    # Distinct objects — the jail env is built from a literal comprehension, not aliased.
    assert jail is not shared, "wavefront_jail_env() returned the SAME object as _agent_env()"

    # The claude surface KEEPS the secrets (its env mirrors the user's shell — by design).
    assert shared.get("ANTHROPIC_API_KEY") == "leak-me-not"
    assert shared.get("AWS_SECRET_ACCESS_KEY") == "leak-me-not"
    assert shared.get("KIMI_API_KEY") == "leak-me-not-kimi"
    # The jail surface (ALLOWLIST) admits NONE of these — named or not — and pins endpoint + HOME.
    for leak in ("ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "KIMI_API_KEY",
                 "GITHUB_TOKEN", "SOME_OTHER_API_KEY"):
        assert leak not in jail, f"jail env leaked {leak} (allowlist breached)"
    assert not any(k.startswith(("ANTHROPIC_", "AWS_")) for k in jail)
    assert not any(k.endswith(("_API_KEY", "_TOKEN")) for k in jail
                   if k not in ("WAVEFRONT_MODEL_API_KEY",)), \
        f"jail env carries a key/token-shaped var: {[k for k in jail if k.endswith(('_API_KEY','_TOKEN'))]}"
    assert jail.get("WAVEFRONT_MODEL_BASE_URL") == config.WAVEFRONT_MODEL_BASE_URL
    assert jail.get("HOME") == "/workspace"
    # The allowlist still admits what wavefront NEEDS (sufficiency, not just safety).
    assert "PATH" in jail, "PATH must be set in the jail env"
    path_entries = jail["PATH"].split(os.pathsep)
    # /opt/arena-tools leads the PATH (toolbox prepended — even if unpopulated, it's first).
    assert path_entries[0] == "/opt/arena-tools", (
        f"PATH should start with /opt/arena-tools, got: {path_entries[0]!r}")
    assert any(e.endswith("/bin") for e in path_entries), (
        f"venv bin not in PATH: {jail['PATH']}")
    assert jail.get("LANG"), "locale (LANG) must pass through — curses/UTF-8 needs it"

    # Mutating the jail dict CANNOT bleed back into the shared claude/codex surface.
    jail["ANTHROPIC_API_KEY"] = "x"
    jail["INJECTED"] = "x"
    fresh = actions._agent_env()
    assert "INJECTED" not in fresh, "mutating the jail dict bled into _agent_env()"
    assert fresh == shared, "_agent_env() changed after mutating the jail dict"


# ===========================================================================
# M1 — jail env carries git identity, UTF-8 locale, soldier username, pip offline flags
# ===========================================================================

def test_ha_s_h_m1_jail_env_git_identity_and_offline_pip():
    """M1: wavefront_jail_env() carries GIT_AUTHOR_EMAIL, UTF-8 LANG, USER==soldier, PIP_NO_INDEX."""
    from crew import arena
    jail = arena.wavefront_jail_env()
    # Git identity (enables `git commit` with no gitconfig).
    assert jail.get("GIT_AUTHOR_NAME") == "wavefront-soldier"
    assert jail.get("GIT_AUTHOR_EMAIL") == "soldier@wavefront.local"
    assert jail.get("GIT_COMMITTER_NAME") == "wavefront-soldier"
    assert jail.get("GIT_COMMITTER_EMAIL") == "soldier@wavefront.local"
    assert jail.get("GIT_CONFIG_NOSYSTEM") == "1"
    # Locale — must be a UTF-8 locale.
    lang = jail.get("LANG", "")
    assert "utf" in lang.lower() or "UTF" in lang, (
        f"LANG must be a UTF-8 locale, got {lang!r}")
    # Username — must not be the host user; must be 'soldier'.
    assert jail.get("USER") == "soldier", f"USER should be 'soldier', got {jail.get('USER')!r}"
    assert jail.get("LOGNAME") == "soldier"
    # Offline pip.
    assert jail.get("PIP_NO_INDEX") == "1"
    assert jail.get("PIP_FIND_LINKS") == "/wheelhouse"
    # PATH starts with /opt/arena-tools.
    assert jail["PATH"].split(os.pathsep)[0] == "/opt/arena-tools"
    # No secret leaks (regression: these were tested by the allowlist tests too).
    for leaked in ("ANTHROPIC_API_KEY", "KIMI_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY"):
        assert leaked not in jail, f"{leaked} should not be in the jail env"


@needs_bwrap
def test_ha_s_h_no_secret_leaks_into_real_jail(tmp_path, monkeypatch):
    """REAL jail: a fake ANTHROPIC_API_KEY/AWS_SECRET_ACCESS_KEY exported in the spawner does
    NOT appear in `env` inside the jail (--clearenv + the --setenv allowlist), while
    WAVEFRONT_MODEL_BASE_URL IS present — AND in the SAME process the claude path's `_agent_env()`
    still carries those keys (the strip is local to the jail, not a global env scrub)."""
    from crew import arena
    monkeypatch.setenv("ANTHROPIC_API_KEY", "leak-me-not-anthropic")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "leak-me-not-token")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "leak-me-not-aws")
    # The allowlist must drop secrets it was never told about by name — these are what the old
    # denylist leaked into a REAL jail (KIMI_API_KEY observed in the bwrap argv on 2026-06-08).
    monkeypatch.setenv("KIMI_API_KEY", "leak-me-not-kimi")
    monkeypatch.setenv("GITHUB_TOKEN", "leak-me-not-gh")
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("ha_s_h_leak", None)
    transcripts = arena.prepare_transcripts("ha_s_h_leak")

    argv = arena.bwrap_argv(["/bin/sh", "-c", "env; echo PROBE_OK"], box,
                            transcripts_dir=transcripts, unshare_net=False)
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    out = cp.stdout
    assert "PROBE_OK" in out, f"jail env probe failed:\nSTDOUT:{out}\nSTDERR:{cp.stderr}"
    # No inherited secret crossed the allowlist — NOT the named ones, NOT the unnamed ones,
    # and not a single secret VALUE (every plant shares the 'leak-me-not' marker).
    for tok in ("ANTHROPIC_", "AWS_SECRET_ACCESS_KEY", "KIMI_API_KEY", "GITHUB_TOKEN"):
        assert tok not in out, f"{tok} leaked into the jail:\n{out}"
    assert "leak-me-not" not in out, f"a secret VALUE leaked into the jail:\n{out}"
    # The allowed endpoint IS present, HOME is the in-jail path, and locale passed through.
    assert "WAVEFRONT_MODEL_BASE_URL=" in out, f"WAVEFRONT_MODEL_BASE_URL missing in jail:\n{out}"
    assert "HOME=/workspace" in out, f"HOME not pinned to /workspace in jail:\n{out}"

    # SAME process: the claude path still KEEPS the secrets — the strip is jail-local only.
    claude_env = actions._agent_env()
    assert claude_env.get("ANTHROPIC_API_KEY") == "leak-me-not-anthropic"
    assert claude_env.get("AWS_SECRET_ACCESS_KEY") == "leak-me-not-aws"
    assert claude_env.get("KIMI_API_KEY") == "leak-me-not-kimi"


# ===========================================================================
# (c) Orphan reaping names the RIGHT parent: killing the PTY-owning parent (ptyd's
#     model) reaps the whole bwrap+inner subtree — --die-with-parent, real kill.
# ===========================================================================

def _pids_matching(token: str) -> list:
    """PIDs whose full cmdline contains `token`, EXCLUDING this test process (whose argv may
    mention the token). pgrep -f matches the whole cmdline."""
    r = subprocess.run(["pgrep", "-f", token], capture_output=True, text=True, encoding="utf-8")
    me = os.getpid()
    return [int(p) for p in r.stdout.split() if p.strip() and int(p) != me]


@needs_bwrap
def test_ha_s_h_kill_ptyd_parent_reaps_jail_subtree(tmp_path, monkeypatch):
    """Spawn a REAL jail the EXACT way ptyd does — a `pty.fork()` child that owns the PTY and
    execs the bwrap argv — then KILL that PTY-owning parent and assert the whole bwrap+inner
    tree is gone. This nails down WHO the parent is: `--die-with-parent` is only as strong as
    "ptyd reliably closes the PTY", and ptyd's parent is the pty.fork child (session.py:125)."""
    import pty  # local import: only needed for this real-kill proof

    from crew import arena
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("ha_s_h_reap", None)
    transcripts = arena.prepare_transcripts("ha_s_h_reap")

    # A unique sentinel woven into the inner command so we can find OUR jail's subtree precisely
    # (and never confuse it with pytest's own argv or another test's jail). The token lands in
    # the bwrap argv (so the bwrap procs match) AND the inner shell forks a long sleep under it.
    sentinel = "HA_S_H_REAP_" + uuid.uuid4().hex
    inner = ["/bin/sh", "-c", f": {sentinel}; sleep 300"]
    argv = arena.bwrap_argv(inner, box, transcripts_dir=transcripts, unshare_net=False)
    assert any(sentinel in a for a in argv), "sentinel must appear in the jail argv"
    assert "--die-with-parent" in argv, "the reaping guarantee (--die-with-parent) is missing!"

    # Fork a child that owns the PTY and execs the jail — byte-for-byte ptyd's session model.
    pid, _master_fd = pty.fork()
    if pid == 0:                                   # ---- child: the PTY-owning "ptyd session" ----
        try:
            os.chdir(str(box))
            os.execvpe(argv[0], argv, arena.wavefront_jail_env())
        except Exception:
            os._exit(127)
        os._exit(127)

    try:
        # Wait for the jail to come up: the bwrap+inner subtree carries the sentinel.
        alive = []
        for _ in range(40):                        # up to ~4s
            alive = _pids_matching(sentinel)
            if alive:
                break
            time.sleep(0.1)
        assert alive, "the jailed subtree never appeared — could not arm the reaping test"

        # KILL the PTY-owning parent (exactly what ptyd does on session teardown / death).
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)

        # --die-with-parent must take the WHOLE bwrap+inner subtree with it. Poll for the reap.
        survivors = alive
        for _ in range(50):                        # up to ~5s for the kernel to deliver PDEATHSIG
            survivors = _pids_matching(sentinel)
            if not survivors:
                break
            time.sleep(0.1)
        assert not survivors, (
            f"jailed subtree SURVIVED killing the PTY-owning parent (orphans leaked): {survivors}\n"
            f"--die-with-parent did not reap the tree — the reaping guarantee is BROKEN")
    finally:
        # Belt-and-suspenders: never leak a sleep across a failed assertion.
        for p in _pids_matching(sentinel):
            try:
                os.kill(p, signal.SIGKILL)
            except ProcessLookupError:
                pass


# ===========================================================================
# M2 — synthetic /etc/passwd + /etc/group + /etc/hosts (real bwrap jail)
# ===========================================================================

@needs_bwrap
def test_ha_s_h_m2_synthetic_etc_passwd_in_real_jail(tmp_path, monkeypatch):
    """M2: inside a REAL jail getpwuid resolves and getuser()==soldier; localhost resolves;
    the bound passwd is synthetic (one soldier line only — NOT the host /etc/passwd)."""
    from crew import arena
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("m2_etc", None)
    transcripts = arena.prepare_transcripts("m2_etc")
    etc = arena.prepare_jail_etc("m2_etc")

    # Write the check script into the box (rw workspace) and run it from there.
    check_py = box / "m2_check.py"
    check_py.write_text(
        "import os, pwd, getpass, socket\n"
        "pw = pwd.getpwuid(os.geteuid())\n"
        "user = getpass.getuser()\n"
        "assert user == 'soldier', f'getuser()={user!r}'\n"
        "results = socket.getaddrinfo('localhost', 80)\n"
        "assert results, 'localhost did not resolve'\n"
        "with open('/etc/passwd') as f:\n"
        "    lines = [l for l in f.read().splitlines() if l.strip()]\n"
        "assert len(lines) == 1, f'expected 1 line in /etc/passwd, got {len(lines)}'\n"
        "assert 'soldier' in lines[0], f'soldier not in passwd: {lines[0]!r}'\n"
        "print('M2_OK')\n"
    , encoding="utf-8")
    argv = arena.bwrap_argv(
        ["python3", "/workspace/m2_check.py"],
        box, transcripts_dir=transcripts, unshare_net=False,
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
    )
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "M2_OK" in cp.stdout, (
        f"M2 etc/passwd checks failed:\nSTDOUT:{cp.stdout}\nSTDERR:{cp.stderr}")
    assert cp.returncode == 0, f"jail exited non-zero: {cp.returncode}\n{cp.stderr}"


# ===========================================================================
# M3 — offline wheelhouse (conditional bind; pip install resolves offline)
# ===========================================================================

@needs_bwrap
def test_ha_s_h_m3_wheelhouse_bind_conditional(tmp_path, monkeypatch):
    """M3: with no wheelhouse dir, spawn succeeds (no bind); with it, pip resolves offline."""
    from crew import arena
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("m3_wheelhouse", None)
    transcripts = arena.prepare_transcripts("m3_wheelhouse")
    etc = arena.prepare_jail_etc("m3_wheelhouse")

    # Without wheelhouse dir — no bind, spawn must succeed.
    argv_no_wh = arena.bwrap_argv(
        ["/bin/sh", "-c", "echo NO_WH_OK"],
        box, transcripts_dir=transcripts, unshare_net=False,
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
        wheelhouse_dir=None,
    )
    # Check that no --ro-bind ... /wheelhouse pair exists (PIP_FIND_LINKS=/wheelhouse in env is ok).
    _argv_triples = list(zip(argv_no_wh, argv_no_wh[1:], argv_no_wh[2:]))
    assert not any(a == "--ro-bind" and c == "/wheelhouse" for a, b, c in _argv_triples), \
        "wheelhouse should not be bound when wheelhouse_dir=None"
    cp = subprocess.run(argv_no_wh, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "NO_WH_OK" in cp.stdout, f"spawn without wheelhouse failed: {cp.stderr}"

    # With a real wheelhouse containing pytest wheels.
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    import subprocess as sp
    dl = sp.run(
        ["pip", "download", "--quiet", "--dest", str(wheelhouse), "pytest"],
        capture_output=True, text=True, timeout=120,
    )
    if dl.returncode != 0 or not any(wheelhouse.iterdir()):
        pytest.skip(
            f"DEGRADED TOOLING: could not download pytest wheel for M3 test: {dl.stderr[:200]}")

    argv_wh = arena.bwrap_argv(
        ["/bin/sh", "-c",
         "pip install --no-index --find-links=/wheelhouse pytest >/dev/null 2>&1 && echo WH_OK"],
        box, transcripts_dir=transcripts, unshare_net=False,
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
        wheelhouse_dir=str(wheelhouse),
    )
    assert "/wheelhouse" in " ".join(argv_wh), "wheelhouse bind missing from argv"
    cp2 = subprocess.run(argv_wh, capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert "WH_OK" in cp2.stdout, (
        f"offline pip install failed:\nSTDOUT:{cp2.stdout}\nSTDERR:{cp2.stderr}")


# ===========================================================================
# M4 — ripgrep toolbox (PATH starts with /opt/arena-tools; conditional bind)
# ===========================================================================

def test_ha_s_h_m4_path_starts_with_arena_tools():
    """M4: PATH in wavefront_jail_env() starts with /opt/arena-tools."""
    from crew import arena
    jail = arena.wavefront_jail_env()
    path_entries = jail["PATH"].split(os.pathsep)
    assert path_entries[0] == "/opt/arena-tools", (
        f"PATH should start with /opt/arena-tools: {jail['PATH']}")


@needs_bwrap
def test_ha_s_h_m4_toolbox_bind_conditional(tmp_path, monkeypatch):
    """M4: with no toolbox dir, spawn succeeds (no bind); with rg present, rg --version works."""
    import shutil as _shutil
    from crew import arena
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("m4_toolbox", None)
    transcripts = arena.prepare_transcripts("m4_toolbox")
    etc = arena.prepare_jail_etc("m4_toolbox")

    # Without toolbox — no bind, spawn succeeds.
    argv_no_tb = arena.bwrap_argv(
        ["/bin/sh", "-c", "echo NO_TB_OK"],
        box, transcripts_dir=transcripts, unshare_net=False,
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
        toolbox_dir=None,
    )
    cp = subprocess.run(argv_no_tb, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "NO_TB_OK" in cp.stdout, f"spawn without toolbox failed: {cp.stderr}"

    # With toolbox: if rg is on host, provision and test in-jail.
    rg_host = _shutil.which("rg")
    if not rg_host:
        pytest.skip(
            "DEGRADED TOOLING: rg not installed on host — cannot provision toolbox for M4 test")
    toolbox = tmp_path / "toolbox"
    toolbox.mkdir()
    _shutil.copy2(rg_host, toolbox / "rg")
    (toolbox / "rg").chmod(0o755)

    argv_tb = arena.bwrap_argv(
        ["/bin/sh", "-c", "rg --version && echo RG_OK"],
        box, transcripts_dir=transcripts, unshare_net=False,
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
        toolbox_dir=str(toolbox),
    )
    assert "/opt/arena-tools" in " ".join(argv_tb), "toolbox bind missing from argv"
    cp2 = subprocess.run(argv_tb, capture_output=True, text=True, timeout=60, encoding="utf-8")
    assert "RG_OK" in cp2.stdout, (
        f"rg in toolbox did not work:\nSTDOUT:{cp2.stdout}\nSTDERR:{cp2.stderr}")


# ===========================================================================
# M5 — probe.sh + invariant.sh run in a real jail
# ===========================================================================

@needs_bwrap
def test_ha_s_h_m5_probe_passes_in_jail(tmp_path, monkeypatch):
    """M5: probe.sh exits 0 inside a real bwrap jail (all tools present + passwd/hosts OK)."""
    import pathlib as _pl
    from crew import arena
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("m5_probe", None)
    transcripts = arena.prepare_transcripts("m5_probe")
    etc = arena.prepare_jail_etc("m5_probe")
    prov = arena.jail_provision_paths()

    probe_sh = _pl.Path(arena.__file__).parent / "probe.sh"
    if not probe_sh.exists():
        pytest.skip("DEGRADED TOOLING: probe.sh not found alongside arena.py")

    scripts_dir = str(probe_sh.parent)
    argv = arena.bwrap_argv(
        ["/bin/sh", "/opt/arena-scripts/probe.sh"],
        box, transcripts_dir=transcripts, unshare_net=False,
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
        wheelhouse_dir=prov.get("wheelhouse_dir"),
        toolbox_dir=prov.get("toolbox_dir"),
        scripts_dir=scripts_dir,
    )
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=120, encoding="utf-8")
    assert cp.returncode == 0, (
        f"probe.sh failed (exit {cp.returncode}):\nSTDOUT:{cp.stdout}\nSTDERR:{cp.stderr}")
    assert "PROBE OK" in cp.stdout, f"PROBE OK not in output:\n{cp.stdout}\n{cp.stderr}"


@needs_bwrap
def test_ha_s_h_m5_invariant_ports_refused(tmp_path, monkeypatch):
    """M5: invariant.sh confirms :8031/:8032 are refused inside the jail (wall intact)."""
    import pathlib as _pl
    from crew import arena
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    box = arena.prepare_box("m5_invariant", None)
    transcripts = arena.prepare_transcripts("m5_invariant")
    etc = arena.prepare_jail_etc("m5_invariant")

    invariant_sh = _pl.Path(arena.__file__).parent / "invariant.sh"
    if not invariant_sh.exists():
        pytest.skip("DEGRADED TOOLING: invariant.sh not found alongside arena.py")

    scripts_dir = str(invariant_sh.parent)
    argv = arena.bwrap_argv(
        ["/bin/sh", "/opt/arena-scripts/invariant.sh"],
        box, transcripts_dir=transcripts, unshare_net=True,  # real netns — wall test
        etc_passwd=etc["passwd"], etc_group=etc["group"], etc_hosts=etc["hosts"],
        scripts_dir=scripts_dir,
    )
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=120, encoding="utf-8")
    # exit 77 = skip (no model on :8090) — acceptable; exit 0 = full pass; exit 1 = wall breached
    assert cp.returncode in (0, 77), (
        f"invariant.sh signalled wall breach (exit {cp.returncode}):\n"
        f"STDOUT:{cp.stdout}\nSTDERR:{cp.stderr}")
    assert "INVARIANT FAIL" not in cp.stderr, (
        f"invariant FAIL — wall breached:\n{cp.stderr}")
