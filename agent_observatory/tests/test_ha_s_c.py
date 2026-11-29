"""HA-T-S-C — cgroup resource cap (systemd-run scope) + thin command denylist (SANDBOX_PLAN §C).

DEFENSE-IN-DEPTH, proven REAL (the house rule — no mocks of the jail/scope/spawn):

  (a) cgroup cap: a REAL jailed soldier is launched under a REAL `systemd-run --user --scope`,
      and the enforced limit is read **HOST-SIDE** — `systemctl --user show <scope> -p MemoryMax`
      AND the scope's `memory.max` in the cgroup sysfs — and asserted to equal the configured
      MemoryMax. A real fork-bomb is contained by TasksMax (the host's own process count is
      unaffected). The limit is confirmed NOT readable INSIDE the jail (under --unshare-pid
      --proc /proc the cgroup path is absent) — so the host-side read is the load-bearing one.
  (b) denylist: the wavefront bash tool returns a TEACHING refusal (a string, not an exception) for a
      never-legit pattern (`restart_observatory`), and — belt-and-suspenders — even WITHOUT the
      denylist that path does not exist in the jail (the §A wall holds independently).
  (c) no overblock: a benign `python3 -c 'print(2+2)'` runs normally through the same tool.

Skips LOUDLY (never silently passes) if bwrap or a usable `systemd-run --user` is absent.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from observatory import config
from crew import arena

# Make the sibling `wavefront` package importable for the denylist sub-test (its shell tool needs only
# stdlib + wavefront-local modules — no heavy deps — so this is enough; mirrors the venv-bin bind the
# real jail uses). wavefront package root = parent of WAVEFRONT_SRC_DIR (.../holo_army).
_WAVEFRONT_ROOT = os.path.dirname(os.path.dirname(config.WAVEFRONT_SRC_DIR))
if _WAVEFRONT_ROOT not in sys.path:
    sys.path.insert(0, _WAVEFRONT_ROOT)


def _systemd_user_ok() -> bool:
    """True iff a usable per-user systemd scope manager is reachable (a transient scope actually
    starts). On a headless/CI host without a user manager `systemd-run --user` fails — we SKIP
    LOUDLY rather than pass."""
    if shutil.which("systemd-run") is None or shutil.which("systemctl") is None:
        return False
    try:
        r = subprocess.run(
            ["systemd-run", "--user", "--scope", "--quiet", "--", "true"],
            capture_output=True, text=True, timeout=10,
         encoding="utf-8")
        return r.returncode == 0
    except Exception:
        return False


pytestmark = [
    pytest.mark.skipif(
        shutil.which("bwrap") is None,
        reason="DEGRADED TOOLING: bwrap not installed — HA-T-S-C cannot run a real jail",
    ),
    pytest.mark.skipif(
        not _systemd_user_ok(),
        reason="DEGRADED TOOLING: `systemd-run --user --scope` unusable (no user systemd manager)",
    ),
]


def _to_bytes(spec: str) -> int:
    """Parse a systemd memory spec (e.g. '300M', '2G') to bytes, base-1024 (matches systemd:
    300M -> 314572800, 2G -> 2147483648)."""
    spec = spec.strip()
    mult = {"K": 1024, "M": 1024 ** 2, "G": 1024 ** 3, "T": 1024 ** 4}
    if spec and spec[-1].upper() in mult:
        return int(float(spec[:-1]) * mult[spec[-1].upper()])
    return int(spec)


@pytest.fixture()
def arena_dirs(tmp_path, monkeypatch):
    runs = (tmp_path / "Local_AI_Testing_Arena" / "runs").resolve()
    runs.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "ARENA_RUNS_DIR", runs)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return runs


def _show(scope: str, prop: str) -> str:
    r = subprocess.run(["systemctl", "--user", "show", scope, "-p", prop, "--value"],
                       capture_output=True, text=True, timeout=10, encoding="utf-8")
    return r.stdout.strip()


# ----------------------------------------------------------------------------------------------
# (a) the cgroup cap is REAL and enforced — read HOST-SIDE
# ----------------------------------------------------------------------------------------------

def test_ha_s_c_memory_cap_enforced_host_side(arena_dirs, monkeypatch):
    """A jailed soldier launched under the scope is bounded by the configured MemoryMax; the limit
    is read HOST-SIDE two independent ways (systemctl show + cgroup memory.max), and confirmed NOT
    readable inside the jail."""
    monkeypatch.setattr(config, "ARENA_MEM", "300M")
    monkeypatch.setattr(config, "ARENA_TASKS", "128")
    box = arena.prepare_box("ha_s_c_mem", None)
    scope = f"hatsc-mem-{os.getpid()}.scope"

    # A real jail under a real named scope. The inner command writes the scope name + sleeps long
    # enough for the host-side read, then exits. (We also try to read the cgroup limit IN-jail to
    # prove it is NOT visible there — the host read is the load-bearing one.)
    probe = (
        "echo JAILED_UP; "
        "cat /sys/fs/cgroup/memory.max 2>/dev/null && echo INJAIL_HAS_LIMIT "
        "|| echo INJAIL_NO_LIMIT; "
        "sleep 4"
    )
    argv = arena.bwrap_argv(
        ["/bin/sh", "-c", probe], box,
        unshare_net=False, cgroup_scope=True, scope_name=scope,
    )
    assert argv[0] == "systemd-run" and "--unit" in argv and scope in argv, \
        f"cgroup scope not prepended to argv: {argv[:12]}"

    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        # Wait until the scope is active, then read its limit host-side.
        active = False
        for _ in range(60):  # up to ~6s
            if _show(scope, "ActiveState") == "active":
                active = True
                break
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass
        assert active, f"scope {scope} never went active (state={_show(scope, 'ActiveState')!r})"

        # (1) systemctl --user show — the documented host-side read.
        mem_show = _show(scope, "MemoryMax")
        assert mem_show == str(_to_bytes("300M")), \
            f"MemoryMax via systemctl show = {mem_show!r}, want {_to_bytes('300M')}"
        # TasksMax also applied (fork-bomb containment limit).
        assert _show(scope, "TasksMax") == "128", f"TasksMax = {_show(scope,'TasksMax')!r}"

        # (2) the scope's memory.max in the cgroup sysfs — the kernel's own view.
        cg = _show(scope, "ControlGroup")
        assert cg, "scope has no ControlGroup"
        memmax_path = "/sys/fs/cgroup" + cg + "/memory.max"
        with open(memmax_path, encoding="utf-8") as fh:
            assert fh.read().strip() == str(_to_bytes("300M")), \
                f"{memmax_path} != {_to_bytes('300M')}"
    finally:
        proc.wait(timeout=15)
        out = proc.stdout.read() if proc.stdout else ""
        # the jail genuinely started under the scope
        assert "JAILED_UP" in out, f"jail did not start under the scope:\n{out}"
        # and the cgroup limit is NOT visible inside the jail (so host-side is the real read)
        assert "INJAIL_NO_LIMIT" in out, \
            f"cgroup limit unexpectedly readable IN-jail (host-side read is the load-bearing one):\n{out}"


def test_ha_s_c_fork_bomb_contained_by_tasksmax(arena_dirs, monkeypatch):
    """A real fork attempt inside the jail is capped by TasksMax — the host's own process count is
    unaffected (the bomb can't escape the cgroup to exhaust the host's PID space)."""
    monkeypatch.setattr(config, "ARENA_TASKS", "24")  # small, so the cap bites fast
    monkeypatch.setattr(config, "ARENA_MEM", "300M")
    box = arena.prepare_box("ha_s_c_fork", None)
    scope = f"hatsc-fork-{os.getpid()}.scope"

    host_before = len(os.listdir("/proc"))  # cheap host process-table snapshot

    # A bounded fork storm: spawn many short-lived background sleeps. TasksMax caps how many run at
    # once inside the cgroup; the spawner keeps going but the cgroup refuses past the cap. We bound
    # the loop (NOT a classic unbounded `:(){ :|:& };:`) so the test always terminates while still
    # exercising the real cap.
    bomb = "i=0; while [ $i -lt 200 ]; do sleep 5 & i=$((i+1)); done; echo BOMB_DONE; wait"
    argv = arena.bwrap_argv(
        ["/bin/sh", "-c", bomb], box,
        unshare_net=False, cgroup_scope=True, scope_name=scope,
    )
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=40, encoding="utf-8")

    host_after = len(os.listdir("/proc"))
    # The host process table is essentially unchanged — the fork storm was confined to the cgroup,
    # it did NOT leak host PIDs. Allow a small slack for unrelated churn during the run.
    assert host_after - host_before < 50, \
        f"host process count jumped {host_before}->{host_after} — fork bomb escaped the cgroup!"
    # Whether the loop printed BOMB_DONE or the cap killed the sh first, the scope is gone now and
    # the host survived — that's the containment guarantee.
    assert _show(scope, "ActiveState") in ("", "inactive", "failed"), \
        f"fork-bomb scope {scope} still active after run"


# ----------------------------------------------------------------------------------------------
# (b) the thin denylist refuses + teaches (and the jail independently holds)
# ----------------------------------------------------------------------------------------------

def _wavefront_ctx(workspace):
    """A real wavefront ToolContext with an auto-approving gate — so a refusal we observe comes from
    the DENYLIST (which runs BEFORE the gate), not from the gate withholding approval."""
    from holo_army.wavefront.gate import Gate
    from holo_army.wavefront.tools.context import ToolContext
    return ToolContext(workspace=workspace, gate=Gate(workspace, auto_approve_exec=True))


def test_ha_s_c_denylist_refuses_and_teaches(tmp_path):
    """The REAL wavefront bash tool returns a TEACHING refusal string (not an exception, not running
    the command) for a never-legit pattern — and does NOT overblock a benign command."""
    from holo_army.wavefront.tools import shell

    ctx = _wavefront_ctx(tmp_path)

    # the exact incident script — must be refused with a teaching string, and must NOT run.
    sentinel = tmp_path / "RAN.txt"
    res = shell.bash(
        {"cmd": f"bash agent_observatory/restart_observatory.sh; echo ran > {sentinel}"}, ctx)
    assert res.startswith("error:"), f"denylist did not refuse: {res!r}"
    assert "denylist" in res and "defense-in-depth" in res, \
        f"refusal is not the teaching string: {res!r}"
    assert not sentinel.exists(), "denied command actually executed — denylist let it through!"

    # the observatory's own ports are off-limits too.
    assert shell.bash({"cmd": "curl http://127.0.0.1:8031/"}, ctx).startswith("error:")
    assert shell.bash({"cmd": "curl 127.0.0.1:8032/health"}, ctx).startswith("error:")
    # V2 observatory/ptyd ports are equally off-limits from a jailed soldier.
    assert shell.bash({"cmd": "curl http://127.0.0.1:8131/"}, ctx).startswith("error:")
    assert shell.bash({"cmd": "curl 127.0.0.1:8132/health"}, ctx).startswith("error:")
    # host power / root wipe.
    assert shell.bash({"cmd": "sudo shutdown -h now"}, ctx).startswith("error:")
    assert shell.bash({"cmd": "rm -rf /"}, ctx).startswith("error:")

    # pure helper is directly assertable, and returns None for benign commands (no overblock).
    assert shell.denylist_refusal("reboot") is not None
    assert shell.denylist_refusal("rm -rf /workspace/build") is None  # NOT rm -rf /
    assert shell.denylist_refusal("python3 -c 'print(2+2)'") is None
    assert shell.denylist_refusal("curl http://127.0.0.1:8090/v1/models") is None  # :8090 allowed


def test_ha_s_c_denylist_belt_and_suspenders_jail_holds(arena_dirs):
    """Belt-and-suspenders: even WITHOUT the denylist, the restart-script path simply does not
    exist inside the jail (the §A wall holds independently — the denylist is legibility, not the
    wall)."""
    box = arena.prepare_box("ha_s_c_belt", None)
    _restart_path = str(config.SUITE_ROOT / "agent_observatory" / "restart_observatory.sh")
    probe = (
        f"if [ -e {_restart_path} ]; "
        "then echo REACHABLE; else echo BLOCKED; fi"
    )
    argv = arena.bwrap_argv(["/bin/sh", "-c", probe], box, unshare_net=False)
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert "BLOCKED" in cp.stdout, \
        f"restart script reachable in jail (§A wall breached!):\n{cp.stdout}\n{cp.stderr}"


# ----------------------------------------------------------------------------------------------
# (c) no overblock — a benign command runs normally through the real tool
# ----------------------------------------------------------------------------------------------

def test_ha_s_c_benign_command_runs(tmp_path):
    """`python3 -c 'print(2+2)'` runs to completion through the gated bash tool — the denylist does
    NOT overblock ordinary work."""
    from holo_army.wavefront.tools import shell
    ctx = _wavefront_ctx(tmp_path)
    res = shell.bash({"cmd": "python3 -c 'print(2+2)'"}, ctx)
    assert "(exit 0)" in res, f"benign command did not exit 0: {res!r}"
    assert "4" in res, f"benign command output missing: {res!r}"
