"""The shipped skills work on any host, not only the one they were written on.

MAC-028 (2026-11-11). `skills/crew-deck` and `skills/crew-train` told an agent to run
`/srv/example/agent_observatory_clone/…/crewctl` and `…/trainctl` — the checkout path of the
original Linux host. On a Mac (checkout under `~/Projects`) every command in them failed with
"No such file or directory". They now carry one shared shell block that resolves the suite
root, and every command uses `$SUITE_ROOT`.

Two things are held here:

* the resolver block really resolves — it is extracted from the Markdown and executed by
  `sh` and `bash` against fake home folders, so the text an agent copies is the text tested;
* host-specific absolute paths appear only where the text says they are the Linux host's.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"
SKILL_FILES = ("crew-deck/SKILL.md", "crew-train/SKILL.md")
RESOLVER_MARK = "# suite-root resolver"
#: Absolute paths that exist on the original Linux host only.
HOST_PATH = re.compile(r"/srv/example|/home/user")
#: A line may name such a path only if it says whose it is.
HOST_LABEL = re.compile(r"Linux[- ]host", re.I)


def _fenced_blocks(text: str) -> list[str]:
    return re.findall(r"```bash\n(.*?)```", text, flags=re.S)


def _resolver(skill: str) -> str:
    blocks = [b for b in _fenced_blocks((SKILLS / skill).read_text(encoding="utf-8"))
              if b.startswith(RESOLVER_MARK)]
    assert len(blocks) == 1, f"{skill}: expected exactly one resolver block, found {len(blocks)}"
    return blocks[0]


def _resolve(shell: str, home: Path, suite_root_env: str | None = None,
             skill: str = SKILL_FILES[0]) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)}
    if suite_root_env is not None:
        env["AGENT_SUITE_ROOT"] = suite_root_env
    script = _resolver(skill) + '\nprintf "RESULT=%s\\n" "${SUITE_ROOT:-}"\n'
    return subprocess.run([shell, "-c", script], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=60)


def _checkout(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "suitectl.py").write_text("# stand-in\n", encoding="utf-8")
    return path


def _result(done: subprocess.CompletedProcess) -> str:
    lines = [ln for ln in done.stdout.splitlines() if ln.startswith("RESULT=")]
    assert len(lines) == 1, done.stdout + done.stderr
    return lines[0][len("RESULT="):]


SHELLS = [s for s in ("sh", "bash", "zsh") if shutil.which(s)]
pytestmark = pytest.mark.skipif(os.name == "nt" or not SHELLS, reason="POSIX shell snippets")


def _candidates() -> list[str]:
    """The checkout locations the resolver tries after $AGENT_SUITE_ROOT, in order, exactly as
    written in its `for d in …` list (``$HOME/…`` or absolute). Read from the resolver itself,
    so these tests follow whatever list a given tree ships."""
    block = _resolver(SKILL_FILES[0])
    found = re.search(r"\bfor d in (.*?); do", block.replace("\\\n", " "), flags=re.S)
    assert found, "the resolver has no `for d in …; do` candidate list"
    return shlex.split(found.group(1))


CANDIDATES = _candidates()
#: Folders under $HOME the resolver tries, relative to $HOME.
HOME_CANDIDATES = [c[len("$HOME/"):] for c in CANDIDATES if c.startswith("$HOME/")]
#: Absolute folders (one machine's own checkout) tried before the home folder; where one really
#: exists, the home-folder cases below cannot be observed on that machine.
FIXED_CANDIDATES = [c for c in CANDIDATES if c.startswith("/")]
on_a_host_without_a_fixed_checkout = pytest.mark.skipif(
    any(os.path.isfile(f"{c}/suitectl.py") for c in FIXED_CANDIDATES),
    reason="this machine's own checkout is a listed absolute location and is found first, by design")


def test_both_skills_carry_the_same_resolver():
    first, second = (_resolver(skill) for skill in SKILL_FILES)
    assert first == second


def test_a_clone_of_the_public_repository_is_a_candidate():
    assert {"Projects/agent_observatory", "agent_observatory"} <= set(HOME_CANDIDATES)


@pytest.mark.parametrize("shell", SHELLS)
@on_a_host_without_a_fixed_checkout
@pytest.mark.parametrize("where", HOME_CANDIDATES)
def test_each_home_folder_location_is_found(shell, tmp_path, where):
    home = tmp_path / "home"
    checkout = _checkout(home / where)
    done = _resolve(shell, home)
    assert done.returncode == 0, done.stderr
    assert _result(done) == str(checkout)
    assert f"suite root: {checkout}" in done.stdout


@pytest.mark.parametrize("shell", SHELLS)
def test_the_env_var_wins_and_may_point_anywhere(shell, tmp_path):
    home = tmp_path / "home"
    _checkout(home / HOME_CANDIDATES[0])
    elsewhere = _checkout(tmp_path / "somewhere else" / "suite")       # a space in the path
    assert _result(_resolve(shell, home, str(elsewhere))) == str(elsewhere)


@pytest.mark.parametrize("shell", SHELLS)
def test_a_wrong_env_var_is_reported_not_replaced_by_another_checkout(shell, tmp_path):
    home = tmp_path / "home"
    _checkout(home / HOME_CANDIDATES[0])                               # present, but not asked for
    done = _resolve(shell, home, str(tmp_path / "not-a-checkout"))
    assert _result(done) == ""
    assert "NOT FOUND" in done.stderr and "not-a-checkout" in done.stderr


@pytest.mark.parametrize("shell", SHELLS)
@on_a_host_without_a_fixed_checkout
def test_no_checkout_anywhere_says_so_and_leaves_the_variable_empty(shell, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    done = _resolve(shell, home)
    assert _result(done) == ""
    assert "NOT FOUND" in done.stderr and "ask the user" in done.stderr


@pytest.mark.parametrize("skill", sorted(p.relative_to(SKILLS).as_posix()
                                         for p in SKILLS.rglob("*.md")))
def test_linux_host_paths_are_only_named_as_linux_host_paths(skill):
    """`/srv/example/…` and `/home/user/…` exist on one machine. A skill line may name one
    only inside the resolver's candidate list or while saying it is the Linux host's — never
    as the command to run."""
    text = (SKILLS / skill).read_text(encoding="utf-8")
    resolver_lines = set()
    for block in _fenced_blocks(text):
        if block.startswith(RESOLVER_MARK):
            resolver_lines.update(block.splitlines())
    offenders = []
    lines = text.splitlines()
    for number, line in enumerate(lines, start=1):
        if not HOST_PATH.search(line) or line in resolver_lines:
            continue
        # The label may sit on the line itself or on the one before it (wrapped prose).
        context = line + " " + (lines[number - 2] if number >= 2 else "")
        if not HOST_LABEL.search(context):
            offenders.append(f"{skill}:{number}: {line.strip()}")
    assert not offenders, "host-specific path not marked as the Linux host's:\n" + "\n".join(offenders)


@pytest.mark.parametrize("skill", SKILL_FILES)
def test_every_suite_command_goes_through_the_resolved_root(skill):
    """The CLIs are not on PATH and the checkout moves: a bare `crewctl …`/`trainctl …` or a
    literal checkout path in a command block is the defect this file exists for."""
    text = (SKILLS / skill).read_text(encoding="utf-8")
    assert "$SUITE_ROOT/agent_observatory/bin/" in text
    for block in _fenced_blocks(text):
        if block.startswith(RESOLVER_MARK):
            continue
        for line in block.splitlines():
            code = line.split("#", 1)[0]
            assert "agent_observatory_clone" not in code, f"{skill}: literal checkout path: {line}"
            assert not re.match(r"\s*(crewctl|trainctl)\b", code), \
                f"{skill}: bare CLI name (not on PATH): {line}"


def test_the_resolved_root_really_holds_what_the_skills_run():
    """The paths the skills build from `$SUITE_ROOT` exist in this checkout."""
    for relative in ("suitectl.py", "start_suite.sh", "agent_observatory/bin/crewctl",
                     "agent_observatory/bin/trainctl", "agent_observatory/restart_observatory.sh",
                     "agent_observatory/Tool/supervisor_status_tracker.py",
                     "agent_observatory/train/agent_config.json",
                     "agent_observatory/docs/reference/TRAIN_CALIBRATION.md"):
        assert (ROOT / relative).exists(), relative
    # The live evidence report is internal; the skill may name it only where it ships.
    report = "docs/train/calibration_probes_2026-10/REPORT.md"
    if report in (ROOT / "skills" / "crew-train" / "SKILL.md").read_text(encoding="utf-8"):
        assert (ROOT / report).exists(), report
