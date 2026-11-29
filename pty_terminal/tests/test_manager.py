"""
Unit tests for SessionManager: caps, spawn/get/list/kill/remove, prune sweep.
"""
import asyncio
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ptyd.manager import SessionManager, SessionLimitError  # noqa: E402


def test_spawn_and_list():
    loop = asyncio.new_event_loop()
    m = SessionManager(max_sessions=4)
    m.bind_loop(loop)
    s = m.spawn(["/bin/sleep", "30"], os.getcwd(), label="sleeper")
    assert m.get(s.id) is s
    infos = m.list()
    assert len(infos) == 1 and infos[0]["label"] == "sleeper"
    m.remove(s.id)
    assert m.get(s.id) is None
    loop.close()


def test_session_cap_enforced():
    loop = asyncio.new_event_loop()
    m = SessionManager(max_sessions=3)
    m.bind_loop(loop)
    made = [m.spawn(["/bin/sleep", "30"], os.getcwd()) for _ in range(3)]
    assert m.live_count == 3
    try:
        m.spawn(["/bin/sleep", "30"], os.getcwd())
        raised = False
    except SessionLimitError:
        raised = True
    assert raised, "cap should have rejected the 4th spawn"
    for s in made:
        m.remove(s.id)
    loop.close()


def test_bad_cwd_rejected():
    loop = asyncio.new_event_loop()
    m = SessionManager()
    m.bind_loop(loop)
    try:
        m.spawn(["/bin/sleep", "1"], "/no/such/dir/xyz")
        raised = False
    except ValueError:
        raised = True
    assert raised
    loop.close()


def test_prune_reaps_dead_then_expires():
    loop = asyncio.new_event_loop()
    m = SessionManager()
    m.bind_loop(loop)
    s = m.spawn(["/bin/sleep", "30"], os.getcwd())
    s.kill(signal.SIGKILL)
    time.sleep(0.15)
    m._sweep()  # reaps the dead child
    assert not s.alive and s.exit_code is not None
    # Dead session is retained briefly, still listed.
    assert any(i["id"] == s.id for i in m.list())
    loop.close()


def test_shutdown_kills_children():
    loop = asyncio.new_event_loop()
    m = SessionManager()
    m.bind_loop(loop)
    s = m.spawn(["/bin/sleep", "60"], os.getcwd())
    pid = s.pid
    m.shutdown(kill_children=True)
    time.sleep(0.2)
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive, "child should be dead after shutdown(kill_children=True)"
    loop.close()


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok:", fn.__name__)
    print("ALL MANAGER TESTS PASSED")


def _pgid(pid):
    try:
        return os.getpgid(pid)
    except OSError:
        return -1


def _alive(pid):
    if not os.path.isdir("/proc"):
        return _ps_state(pid) not in ("", "Z")       # macOS: no /proc (MAC-021)
    try:
        return open(f"/proc/{pid}/stat").read().split()[2] != "Z"
    except OSError:
        return False


def _ps_state(pid):
    """First letter of ps(1)'s process state ("Z" = zombie), "" when the pid is gone.

    Used only where there is no /proc (macOS); Linux keeps reading /proc exactly as before."""
    import subprocess
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    return done.stdout.strip()[:1]


def _group_members(pgid):
    if os.path.isdir("/proc"):
        return [int(d) for d in os.listdir("/proc") if d.isdigit() and _pgid(int(d)) == pgid]
    import subprocess
    done = subprocess.run(["ps", "-axo", "pid=,pgid="], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=True)
    rows = (line.split() for line in done.stdout.splitlines())
    return [int(row[0]) for row in rows if len(row) == 2 and int(row[1]) == pgid]


def test_remove_reaps_the_whole_process_group():
    # A closed pane must NEVER leave orphaned child processes alive. The session leader leads its own
    # process group (pty.fork setsid); a CLI that forks workers (kimi-code, node/electron trees)
    # leaks them if only the leader pid is signalled — they re-parent to a subreaper and outlive the
    # closed pane. remove() must killpg the WHOLE group. (2026-07-21 leak.)
    m = SessionManager()
    s = m.spawn(["bash", "-c", "sleep 30 & exec sleep 30"], os.getcwd())
    time.sleep(0.6)
    pgid = os.getpgid(s.pid)
    members = _group_members(pgid)
    assert len(members) >= 2, f"expected leader + child in the group, got {members}"
    m.remove(s.id)
    time.sleep(0.6)
    survivors = [p for p in members if _alive(p)]
    for p in members:                       # belt-and-braces cleanup if the assert is about to fail
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    assert not survivors, f"closed pane left processes ALIVE: {survivors}"
