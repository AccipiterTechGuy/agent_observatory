"""Parity: the Python role dispatcher (``common/role_cli.py``) vs the retired bash ones.

The portable-role-scripts card replaced the generated bash dispatchers (``bin/train``,
``bin/crew``) with ONE stdlib-only Python dispatcher. Linux behaviour must stay
byte-identical, and this is the proof: every scenario below builds TWO fresh scratch run dirs
from the same state — one laid out by today's writer (``runs.write_run_cli`` /
``manifest.write_crew_cli``), one carrying the OLD bash dispatcher (kept verbatim as a fixture in
``tests/fixtures/bash_role_dispatchers/``) and the old bash wrappers — runs the SAME commands
through each, and asserts identical exit codes, stdout, stderr, log.md and side files. Only the
timestamps (and each side's own root path) are normalised.

Covered: every train subcommand (incl. the operator calling ``bin/train`` directly), every crew
subcommand on an engine-A and an engine-C crew, the ``--work-order`` variant, and the jailed
``lean`` variant inside a real bwrap jail. Linux only: the old scripts need GNU date/realpath
and ``flock(1)``.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conveyor_engine import runs
from crew import arena, manifest, roles
from crew.models import CrewMember, CrewState, role_token
from observatory import config
from observatory.platform import current_os

pytestmark = pytest.mark.skipif(
    current_os() != "linux" or not all(shutil.which(t) for t in ("bash", "flock", "realpath")),
    reason="the bash reference needs Linux bash + flock(1) + GNU date/realpath")

FIX = Path(__file__).resolve().parent / "fixtures" / "bash_role_dispatchers"
OLD_TRAIN = (FIX / "train_dispatcher.bash").read_text(encoding="utf-8")
OLD_CREW = (FIX / "crew_dispatcher.bash").read_text(encoding="utf-8")

RID = "2026-10-26_0901"
CID = "2026-10-26_0902"

_ISO = re.compile(rb"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}")
_EPOCH = re.compile(rb'"requested_ts": \d+')
_STAMP = re.compile(r"\d{8}T\d{6}")


def _chmod_x(p: Path) -> None:
    p.chmod(0o755)


def _fresh_env(extra=None) -> dict:
    """A fresh shell's worth of environment (PATH for the bash side's /usr/bin/env bash)."""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": os.environ.get("HOME", "/root"),
           "LANG": "C.UTF-8"}
    if "TZ" in os.environ:
        env["TZ"] = os.environ["TZ"]
    env.update(extra or {})
    return env


class Side:
    """One of the two scratch roots (``old`` = bash, ``new`` = Python)."""

    def __init__(self, root: Path, d: Path) -> None:
        self.root, self.d = root, d

    def run(self, who: str, args, env=None):
        argv = [str(self.d / "bin" / who)]
        for a in args:
            argv.append(a.replace("<DIR>", str(self.d)))
        cp = subprocess.run(argv, capture_output=True, env=_fresh_env(env), timeout=120)
        return cp.returncode, self.norm(cp.stdout), self.norm(cp.stderr)

    def norm(self, data: bytes) -> bytes:
        data = data.replace(str(self.root).encode(), b"<ROOT>")
        return _EPOCH.sub(b'"requested_ts": <EPOCH>', _ISO.sub(b"<ISO>", data))

    def snapshot(self, top: Path) -> dict:
        """Every file under ``top`` except the dispatcher's own ``bin/`` — name → content."""
        out = {}
        for p in sorted(top.rglob("*")):
            rel = p.relative_to(top)
            if p.is_dir() or (rel.parts and "bin" in rel.parts):
                continue
            out[_STAMP.sub("<STAMP>", rel.as_posix())] = self.norm(p.read_bytes())
        return out


def _assert_same(old: Side, new: Side, steps, top_of=lambda s: s.d) -> None:
    for step in steps:
        if callable(step):                       # a setup action applied to BOTH sides
            step(old)
            step(new)
            continue
        who, args, *rest = step
        env = rest[0] if rest else None
        got_old, got_new = old.run(who, args, env), new.run(who, args, env)
        assert got_new == got_old, (
            f"{who} {args!r} diverged\n old: {got_old!r}\n new: {got_new!r}")
    assert new.snapshot(top_of(new)) == old.snapshot(top_of(old))


# =========================================================================== the train

def _old_train_bin(d: Path, coder2: bool) -> None:
    """The run's bin/ exactly as the retired write_run_cli laid it out."""
    b = d / "bin"
    shutil.rmtree(b)
    b.mkdir()
    (b / "train").write_text(OLD_TRAIN.replace("__OBS_ROOT__", runs._shq(str(runs._main_suite_root()))),
                             encoding="utf-8")
    _chmod_x(b / "train")
    for code in (*runs.ROLE_KEYS, *(("CO2",) if coder2 else ())):
        tok = runs.ROLE_TOKEN[code]
        (b / tok).write_text(
            "#!/usr/bin/env bash\n"
            f'exec "{d}/bin/train" --dir "{d}" --role "{tok}" --name "{runs._shq(runs.ROLE_TITLE[code])}" "$@"\n',
            encoding="utf-8")
        _chmod_x(b / tok)


@pytest.fixture
def train_pair(tmp_path, monkeypatch):
    """Build (old, new) for one fresh run; ``coder2`` / ``repo_root`` pick the run's shape."""
    def build(*, coder2: bool = False, repo_root: str = ""):
        sides = []
        for name in ("old", "new"):
            root = tmp_path / name
            monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(root / "train_runs"))
            seat = {"agent": "claude", "model": "auto", "effort": "auto"}
            roles_map = {"SU": seat, "CO": seat, "AU": seat, **({"CO2": seat} if coder2 else {})}
            d = runs.prepare_run(RID, card_slug="parity-card", workspace="/tmp/parity-ws",
                                 roles=roles_map, repo_root=repo_root, branch="train/parity")
            # run.json carries updated_at: pin it so the two sides compare byte for byte
            data = json.loads((d / "run.json").read_text(encoding="utf-8"))
            for k in ("created_at", "updated_at"):
                data[k] = "2026-10-26T09:00:00+00:00"
            (d / "run.json").write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            if name == "old":
                _old_train_bin(d, coder2)
            sides.append(Side(root, d))
        return sides
    return build


def _edit_run_json(**changes):
    def apply(side: Side) -> None:
        p = side.d / "run.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        data.update(changes)
        p.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    return apply


def _active(lane_file: str, run_id: str, pid: int):
    def apply(side: Side) -> None:
        (side.d.parent / lane_file).write_text(
            json.dumps({"run_id": run_id, "pid": pid, "lane": 1}, indent=2), encoding="utf-8")
    return apply


def _dead_pid() -> int:
    """A pid no process holds. Not a just-exited child's pid: Windows hands a freed pid
    straight to the next new process, so that one can be live again. 4194308 is above
    Linux's PID_MAX_LIMIT and macOS's 99998, and far beyond any pid Windows allocates."""
    return 4_194_308


def test_train_worker_and_gate_subcommands_match(train_pair):
    old, new = train_pair()
    _assert_same(old, new, [
        ("coder", ["join"]),
        ("coder", ["log", "implemented the parser — ünïcode, $dollars, `ticks` and \\back"]),
        ("coder", ["log", ""]),
        ("coder", ["log"]),
        ("coder", ["log", "two\nlines"]),
        ("coder", ["done"]),
        ("coder", ["done", ""]),
        ("coder", ["done", "finished the card"]),
        ("auditor", ["verdict", "PASS", "looks good"]),
        ("auditor", ["verdict", "NEEDS_FIX"]),
        ("auditor", ["verdict", "FAIL", "broken", "extra"]),
        ("auditor", ["verdict", "MAYBE", "x"]),
        ("auditor", ["verdict"]),
        ("coder", ["blocker"]),
        ("coder", ["blocker", "need a key"]),
        ("coder", ["question"]),
        ("coder", ["question", "which port?"]),
        ("coder", ["question", "--operator"]),
        ("coder", ["question", "--operator", ""]),
        ("coder", ["question", "--operator", "ship it or hold?"]),
        ("coder", []),
        ("coder", [""]),
        ("coder", ["nosuch", "x"]),
        ("coder", ["--bogus", "log", "x"]),
        ("coder", ["msg", "auditor", "hi"]),       # a crew-only command: unknown on the train
        ("coder", ["status"]),
        ("auditor", ["status"]),
        # the operator logs through the run's own dispatcher, flags and all
        ("train", ["--dir", "<DIR>", "--role", "operator", "--name", "Operator", "log",
                   "OPERATOR RULING: go ahead"]),
        ("train", ["--dir", "<DIR>", "--role", "operator", "--name", "Operator", "status"]),
    ])


def test_train_supervisor_adjudication_matches(train_pair):
    old, new = train_pair()
    _assert_same(old, new, [
        ("coder", ["blocker-real", "x"]),
        ("auditor", ["blocker-overruled", "x"]),
        ("supervisor", ["blocker-real", "needs root"]),
        ("supervisor", ["blocker-real"]),
        ("supervisor", ["blocker-overruled", "the spec answers it"]),
        ("supervisor", ["blocker-overruled"]),
        ("coder", ["blocker-hold", "q"]),
        ("supervisor", ["blocker-hold"]),
        ("supervisor", ["blocker-hold", "pick a vendor"]),
        ("supervisor", ["blocker-hold", "--to", "SU", "pick a vendor"]),
        ("supervisor", ["blocker-hold", "--to", "CO", "pick a vendor"]),
        ("supervisor", ["blocker-hold", "--to", "AU", "pick a vendor"]),
        ("supervisor", ["blocker-hold", "--to"]),
        ("supervisor", ["blocker-hold", "--to", "SU"]),
        ("supervisor", ["blocker-hold", "--to", "", "q"]),
    ])


def test_train_switch_coder_matches(train_pair):
    old, new = train_pair(coder2=True)
    _assert_same(old, new, [
        ("coder", ["switch-coder", "x"]),
        ("auditor", ["switch-coder"]),
        ("auditor", ["switch-coder", "coder 1 is stuck on the build"]),
        ("auditor", ["switch-coder", "again"]),
        ("auditor", ["verdict", "NEEDS_FIX", "over to coder 2"]),
        ("coder", ["log", "before the engine acted"]),
        _edit_run_json(coder_switch={"at": "2026-10-26T09:01:00+00:00", "by": "auditor"}),
        ("coder", ["log", "too late"]),
        ("coder", ["done", "too late"]),
        ("coder", ["nosuch"]),
        ("coder", ["status"]),
        ("coder", []),
        ("coder2", ["join"]),
        ("coder2", ["done", "finished it"]),
    ])


def test_train_switch_coder_without_a_second_coder_matches(train_pair):
    old, new = train_pair(coder2=False)
    _assert_same(old, new, [
        ("auditor", ["switch-coder", "coder 1 is stuck"]),
    ])


def test_train_operator_switch_counts_as_switched(train_pair):
    old, new = train_pair(coder2=True)
    _assert_same(old, new, [
        ("train", ["--dir", "<DIR>", "--role", "operator", "--name", "Operator", "log",
                   "CODER SWITCH: operator says so"]),
        ("auditor", ["switch-coder", "again"]),
    ])


def test_train_landed_matches(train_pair):
    old, new = train_pair()
    _assert_same(old, new, [
        ("coder", ["landed"]),
        ("supervisor", ["landed"], {"TRAIN_LANDED_WAIT_S": "0"}),
        ("supervisor", ["landed"], {"TRAIN_LANDED_WAIT_S": "1"}),
        _edit_run_json(status="shipped"),
        ("supervisor", ["landed"], {"TRAIN_LANDED_WAIT_S": "0"}),   # seq 1 0: never even checks
        ("supervisor", ["landed"], {"TRAIN_LANDED_WAIT_S": "5"}),
    ])


def test_train_landing_check_and_queue_restart_on_an_observatory_run(train_pair):
    old, new = train_pair(repo_root=str(runs._main_suite_root()))
    _assert_same(old, new, [
        ("supervisor", ["landing-check"]),
        _active(".active.lane3.json", RID, os.getpid()),             # this run itself: no hold
        _active(".active.lane2.json", "2026-10-26_0777", _dead_pid()),   # dead engine: no hold
        ("supervisor", ["landing-check"]),
        _active(".active.lane2.json", "2026-10-26_0778", 1),   # init: EPERM unless root — kill -0 says no
        ("supervisor", ["landing-check"]),
        _active(".active.json", "2026-10-26_0888", os.getpid()),     # a live other run: HOLD
        ("supervisor", ["landing-check"]),
        ("coder", ["landing-check"]),
        ("coder", ["queue-restart"]),
        ("supervisor", ["queue-restart"]),
        ("supervisor", ["queue-restart"]),
    ], top_of=lambda s: s.d.parent)


def test_train_landing_check_on_a_foreign_repo(train_pair):
    old, new = train_pair(repo_root="/srv/somewhere/else")
    _assert_same(old, new, [
        _active(".active.json", "2026-10-26_0888", os.getpid()),
        ("supervisor", ["landing-check"]),
        ("supervisor", ["queue-restart"]),
    ], top_of=lambda s: s.d.parent)


@pytest.mark.parametrize("repo_root", ["", "~/not-the-observatory", "~"])
def test_train_repo_root_forms_match(train_pair, repo_root):
    old, new = train_pair(repo_root=repo_root)
    _assert_same(old, new, [("supervisor", ["landing-check"])], top_of=lambda s: s.d.parent)


def test_train_status_truncates_like_sed_and_tail(train_pair):
    old, new = train_pair()

    def grow(side: Side) -> None:
        with open(side.d / "log.md", "a", encoding="utf-8") as fh:
            for i in range(40):
                fh.write(f"[2026-10-26T09:00:{i:02d}+00:00] Coder (coder): line {i}\n")
            fh.write("a last line with no newline")
        _edit_run_json(**{f"k{i:02d}": i for i in range(50)})(side)
    _assert_same(old, new, [grow, ("coder", ["status"])])


# ============================================================================ the crew

GOAL = "Build a thing.\n\n- with a list\nNote: column-0 text inside the goal\n"


def _crew_state(engine: str, runtimes: dict) -> CrewState:
    order = ["PL", "CO", "AU"]
    return CrewState(
        crew_id=CID, engine=engine, preset="S3", goal=GOAL, order=order,
        members={c: CrewMember(role=c, pane_id=f"p{i}", name=runtimes.get(c, "claude"),
                               runtime=runtimes.get(c, "claude"))
                 for i, c in enumerate(order)},
        workspace="/tmp/parity-ws", created_at="2026-10-26T09:00:00+00:00")


def _old_crew_bin(state: CrewState, cd: Path) -> None:
    """The crew's bin/ exactly as the retired write_crew_cli laid it out."""
    b = cd / "bin"
    shutil.rmtree(b)
    b.mkdir()
    (b / "crew").write_text(OLD_CREW, encoding="utf-8")
    _chmod_x(b / "crew")
    for code, m in state.members.items():
        tok = role_token(code)
        name = m.name or manifest.ROLE_TITLES.get(code.split("#", 1)[0], tok)
        lean = config.CREW_RUNTIME_POLICY.get(m.runtime or "", {}).get("briefing") == "lean"
        crew_path = "/workspace/.crew" if lean else str(cd)
        wo = (f' --work-order "{roles.plan_path(crew_path + "/state" if lean else cd, jail=lean)}"'
              if roles.is_after_plan(code, state) else "")
        wrapper = (
            "#!/usr/bin/env bash\n"
            f'exec "{crew_path}/bin/crew" --dir "{crew_path}/state" --code "{code}" '
            f'--role "{tok}" --name "{manifest._shq(name)}"{wo} "$@"\n'
            if lean else
            "#!/usr/bin/env bash\n"
            f'exec "{cd}/bin/crew" --dir "{cd}" --code "{code}" '
            f'--role "{tok}" --name "{manifest._shq(name)}"{wo} "$@"\n'
        )
        (b / tok).write_text(wrapper, encoding="utf-8")
        _chmod_x(b / tok)


@pytest.fixture
def crew_pair(tmp_path, monkeypatch):
    def build(engine: str = "A", runtimes=None):
        sides = []
        for name in ("old", "new"):
            root = tmp_path / name
            monkeypatch.setattr(config, "CREW_RUNS_DIR", root / "crew_runs")
            st = _crew_state(engine, runtimes or {})
            manifest.init_crew(st)
            cd = manifest.crew_dir(CID)
            md = cd / "crew.md"     # pin updated_at so both sides' crew.md compare byte for byte
            md.write_text(re.sub(r"updated_at: .*", "updated_at: '2026-10-26T09:00:00+00:00'",
                                 md.read_text(encoding="utf-8")), encoding="utf-8")
            if name == "old":
                _old_crew_bin(st, cd)
            sides.append(Side(root, cd))
        return sides
    return build


_CREW_STEPS = [
    ("coder", ["join"]),
    ("coder", ["log", "built it — ünïcode, $x, `y`"]),
    ("coder", ["log"]),
    ("coder", ["done"]),
    ("coder", ["done", "finished"]),
    ("auditor", ["verdict", "PASS", "ok"]),
    ("auditor", ["verdict", "REJECT", "out of scope"]),
    ("auditor", ["verdict", "NEEDS_FIX"]),
    ("auditor", ["verdict", "MAYBE", "x"]),
    ("coder", ["blocker"]),
    ("coder", ["blocker", "need a key"]),
    ("coder", ["question"]),
    ("coder", ["question", "--operator", "x"]),    # the crew has no --operator form
    ("coder", ["msg", "auditor", "please look at the diff"]),
    ("coder", ["msg", "auditor"]),
    ("coder", ["msg"]),
    ("coder", ["take"]),
    ("coder", ["take", "my"]),
    ("planner", ["directive", "coder", "build the parser"]),
    ("planner", ["directive", "coder"]),
    ("planner", ["directive"]),
    ("coder", ["landing-check"]),                  # a train-only command: unknown on the crew
    ("coder", []),
    ("coder", ["nosuch"]),
    ("planner", ["status"]),                       # before the plan: crew.md as-is
    ("coder", ["status"]),                         # after the plan: --work-order, goal redacted
    ("auditor", ["status"]),
    ("crew", ["--dir", "<DIR>", "--role", "operator", "--name", "Operator", "log", "hi"]),
]


def test_crew_engine_a_subcommands_match(crew_pair):
    old, new = crew_pair("A")
    # the --work-order variant really is in play (the bash wrapper and the launcher both bake it)
    assert "--work-order" in (new.d / "bin" / "coder").read_text(encoding="utf-8")
    assert "--work-order" not in (new.d / "bin" / "planner").read_text(encoding="utf-8")
    _assert_same(old, new, _CREW_STEPS)


def test_crew_engine_c_refuses_routing_identically(crew_pair):
    old, new = crew_pair("C")
    _assert_same(old, new, [
        ("coder", ["msg", "auditor", "hi"]),
        ("planner", ["directive", "coder", "x"]),
        ("coder", ["log", "still logs"]),
    ])


def test_crew_status_redaction_edge_shapes_match(crew_pair):
    old, new = crew_pair("A")

    def reshape(side: Side) -> None:
        md = side.d / "crew.md"
        text = md.read_text(encoding="utf-8")
        md.write_text(text + "\n" + "\n".join(f"tail line {i}" for i in range(60)), encoding="utf-8")
    _assert_same(old, new, [reshape, ("coder", ["status"]), ("planner", ["status"])])


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="the lean variant runs in a real bwrap jail")
def test_crew_lean_variant_inside_a_real_jail(crew_pair, tmp_path, monkeypatch):
    """The jailed soldier's launcher runs ONLY what the jail can see: the dispatcher copy through
    the read-only /workspace/.crew/bin bind and a Python on the /usr bind. The old bash wrapper
    and the new launcher each run in a real jail with IDENTICAL binds (arena.bwrap_argv, nothing
    added to either side) and must match byte for byte — with ONE known, asserted exception.

    THE EXCEPTION (a Linux behaviour change, inside the jail only): the bash dispatcher reads
    crew.md's front matter with awk, and on a Debian/Ubuntu host /usr/bin/awk is a symlink into
    /etc/alternatives, which the jail does not bind. So in a real jail the OLD lean dispatcher
    printed NO crew state under `status --work-order`, and its engine-C `msg`/`directive`
    refusal never fired (`awk: not found` -> empty engine -> routing allowed). The Python
    dispatcher needs no awk, so in the jail it does what the bash one does everywhere awk
    exists (proven on the host by the engine-A/engine-C parity tests above). Where the jail CAN
    reach awk, there is no exception and every command must match outright."""
    old, new = crew_pair("A", runtimes={"CO": "local"})
    launcher = (new.d / "bin" / "coder").read_text(encoding="utf-8")
    assert '--dir "/workspace/.crew/state"' in launcher
    assert '"/workspace/.crew/bin/lib/role_cli.py"' in launcher
    assert '--work-order "/workspace/.crew/state/PLAN.md"' in launcher
    # the wavefront binds are irrelevant here; point them at empty dirs so the jail builds anywhere
    for attr in ("WAVEFRONT_SRC_DIR", "WAVEFRONT_VENV_DIR"):
        empty = tmp_path / attr.lower()
        empty.mkdir()
        monkeypatch.setattr(config, attr, str(empty))

    def jail_argv(side: Side, inner):
        box = tmp_path / ("box_" + side.root.name)
        box.mkdir(exist_ok=True)
        return arena.bwrap_argv(inner, box, crew_bin_dir=str(side.d / "bin"),
                                crew_state_dir=str(side.d), unshare_net=True)

    def in_jail(side: Side, args):
        cp = subprocess.run(jail_argv(side, ["/workspace/.crew/bin/coder", *args]),
                            capture_output=True, timeout=60)
        return cp.returncode, side.norm(cp.stdout), side.norm(cp.stderr)

    awk_in_jail = subprocess.run(jail_argv(old, ["/bin/sh", "-c", "command -v awk"]),
                                 capture_output=True, timeout=60).returncode == 0

    for args in (["join"], ["log", "from inside the jail — ü"], ["done", "jailed and done"],
                 ["msg", "auditor", "hello from the jail"], ["verdict", "MAYBE"], ["status"],
                 ["nosuch"]):
        got_old, got_new = in_jail(old, args), in_jail(new, args)
        assert got_old[0] in (0, 2), f"the bash reference itself failed in the jail: {got_old!r}"
        if args == ["status"] and not awk_in_jail:
            # the exception: same exit code, same header + work-order note + log tail; the new
            # one ALSO prints the redacted crew state the awk-less bash could not
            assert got_new[0] == got_old[0] == 0 and got_new[2] == got_old[2] == b""
            head, tail = got_old[1].split(b"--- recent log ---\n")
            assert b"crew_id:" not in got_old[1], "bash had awk after all — no exception expected"
            assert got_new[1].startswith(head + b"crew_id: 2026-10-26_0902\nengine: A\n")
            assert got_new[1].endswith(b"--- recent log ---\n" + tail)
            assert b"Build a thing" not in got_new[1]            # the goal stays redacted
            continue
        assert got_new == got_old, f"{args!r} diverged in the jail\n old: {got_old!r}\n new: {got_new!r}"
    assert "(coder): joined, ready." in (new.d / "log.md").read_text(encoding="utf-8")
    assert new.snapshot(new.d) == old.snapshot(old.d)

    # engine C: the refusal reads crew.md through the state bind
    for side in (old, new):
        md = side.d / "crew.md"
        md.write_text(md.read_text(encoding="utf-8").replace("\nengine: A\n", "\nengine: C\n", 1),
                      encoding="utf-8")
    got_old, got_new = in_jail(old, ["msg", "auditor", "x"]), in_jail(new, ["msg", "auditor", "x"])
    assert got_new[0] == 2 and b"'msg' is not available on this crew" in got_new[2], got_new
    if awk_in_jail:
        assert got_new == got_old
    else:
        # the exception: the awk-less bash let a jailed soldier address another pane on an
        # engine-C crew (rc 0, the @-message logged and dropped in the inbox); the new refuses
        assert got_old == (0, b"", b""), got_old
        assert "@auditor x" in (old.d / "log.md").read_text(encoding="utf-8")
        assert "@auditor x" not in (new.d / "log.md").read_text(encoding="utf-8")


# ===================================================================== launcher shape

def test_launchers_run_from_an_empty_environment(train_pair, crew_pair):
    """`bin/<role>` needs NO environment at all — not even PATH (the sh launcher execs absolute
    paths)."""
    _old, new = train_pair()
    cp = subprocess.run([str(new.d / "bin" / "coder"), "join"], env={}, capture_output=True)
    assert cp.returncode == 0, cp.stderr
    _old, crew_new = crew_pair("A")
    cp = subprocess.run([str(crew_new.d / "bin" / "coder"), "join"], env={}, capture_output=True)
    assert cp.returncode == 0, cp.stderr
    assert "(coder): joined, ready." in (crew_new.d / "log.md").read_text(encoding="utf-8")


def test_launcher_is_posix_sh_running_the_frozen_copy(train_pair):
    _old, new = train_pair()
    text = (new.d / "bin" / "coder").read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\nexec ")
    assert f'"{sys.executable}" -I -B "{new.d}/bin/lib/role_cli.py" train ' in text
    assert f'--dir "{new.d}" --role "coder" --name "Coder" "$@"' in text
    assert not any(tool in text for tool in ("bash", "flock", "date", "realpath"))
    # the frozen copy IS today's dispatcher, and the platform package travels with it
    src = Path(runs.__file__).resolve().parents[1] / "common" / "role_cli.py"
    assert (new.d / "bin" / "lib" / "role_cli.py").read_bytes() == src.read_bytes()
    assert (new.d / "bin" / "lib" / "observatory" / "platform" / "posix" / "locking.py").is_file()
    assert (new.d / "bin" / "lib" / "observatory" / "platform" / "windows" / "locking.py").is_file()
    assert not list((new.d / "bin").rglob("__pycache__")), "-B: the launchers must not write caches"
    assert not (new.d / "bin" / "coder.cmd").exists(), "the .cmd twin is Windows-only"


def test_frozen_dispatcher_runs_on_a_bare_interpreter(train_pair):
    """`-S`: no site-packages at all (no psutil) — what a jailed soldier's base interpreter may
    offer. The dispatcher and the platform package it freezes must import stdlib-only."""
    _old, new = train_pair()
    cp = subprocess.run([sys.executable, "-I", "-S", "-B", str(new.d / "bin" / "lib" / "role_cli.py"),
                         "train", "--dir", str(new.d), "--role", "coder", "--name", "Coder",
                         "log", "bare interpreter"], env={}, capture_output=True)
    assert cp.returncode == 0, cp.stderr
    assert "(coder): bare interpreter" in (new.d / "log.md").read_text(encoding="utf-8")


def test_jailed_launcher_falls_back_when_the_base_interpreter_is_not_visible(crew_pair, tmp_path):
    """A base install outside /usr (pyenv, uv, a CI tool cache) is invisible inside the jail:
    the jailed launcher tries its candidates in order instead of failing with `exec: not found`."""
    from common import role_cli
    _old, new = crew_pair("A")
    launcher = tmp_path / "coder"
    role_cli.write_launcher(launcher, kind="crew", script=new.d / "bin" / "lib" / "role_cli.py",
                            python=["/nonexistent/base/python3", sys.executable],
                            flags=(("--dir", str(new.d)), ("--role", "coder"), ("--name", "Jailed")))
    text = launcher.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n") and text.rstrip().endswith('"$@"')
    cp = subprocess.run([str(launcher), "log", "after the fallback"], env={}, capture_output=True)
    assert cp.returncode == 0, cp.stderr
    assert "Jailed (coder): after the fallback" in (new.d / "log.md").read_text(encoding="utf-8")
    # what the writer bakes for a real lean member: the base interpreter first, the distro's next
    assert role_cli.interpreter(jailed=True)[1:] == [p for p in ("/usr/bin/python3", "/bin/python3")
                                                     if p != role_cli.interpreter(jailed=True)[0]]


def test_crlf_crew_md_still_shows_its_front_matter_and_refuses_routing(crew_pair):
    """crew.md is written in text mode, so on Windows its lines end in CRLF: the front-matter
    markers must still match (the redacted status and the engine-C refusal both read them)."""
    _old, new = crew_pair("C")
    md = new.d / "crew.md"
    md.write_bytes(md.read_bytes().replace(b"\n", b"\r\n"))
    rc, out, _err = new.run("coder", ["status"])
    assert rc == 0 and b"crew_id: 2026-10-26_0902\r\n" in out and b"Build a thing" not in out
    rc, _out, err = new.run("coder", ["msg", "auditor", "hi"])
    assert rc == 2 and b"'msg' is not available on this crew" in err


def test_frozen_dispatcher_landing_check_on_a_bare_interpreter(train_pair):
    """`-S`: no site-packages, so no psutil. landing-check's liveness probe of another lane's
    engine pid must still answer — HOLD (rc 3) for a live pid, SAFE for a dead one — exactly
    as `kill -0` did in the bash dispatcher."""
    _old, new = train_pair(repo_root=str(runs._main_suite_root()))
    argv = [sys.executable, "-I", "-S", "-B", str(new.d / "bin" / "lib" / "role_cli.py"), "train",
            "--obs-root", runs._shq(str(runs._main_suite_root())), "--dir", str(new.d),
            "--role", "supervisor", "--name", "Supervisor", "landing-check"]
    _active(".active.json", "2026-10-26_0888", os.getpid())(new)
    cp = subprocess.run(argv, env={}, capture_output=True)
    assert cp.returncode == 3, cp.stderr
    assert b"HOLD \xe2\x80\x94 run 2026-10-26_0888 (pid " in cp.stdout and not cp.stderr
    _active(".active.json", "2026-10-26_0888", _dead_pid())(new)
    cp = subprocess.run(argv, env={}, capture_output=True)
    assert cp.returncode == 0 and cp.stdout.startswith(b"SAFE"), (cp.stdout, cp.stderr)
