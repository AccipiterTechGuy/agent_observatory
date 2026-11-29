"""Security audit 2026-11-14, item 7 — a crew's ``base_ref`` reached ``git worktree add`` as a raw
positional (``POST /api/crew`` body -> crew.service.create -> crew.workspace.prepare). A value
starting with ``-`` is parsed by git as an OPTION (``--no-checkout``, ``--force``, ``--lock``,
``--orphan`` ...). Now it is validated (API 400 + workspace refusal), resolved to a commit with
``git rev-parse --verify``, and passed after ``--``.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from crew import workspace


@pytest.fixture
def repo(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    from observatory import config
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")   # plain-dir fallback
    r = tmp_path / "repo"
    r.mkdir()

    def g(*a):
        subprocess.run(["git", *a], cwd=str(r), check=True, capture_output=True)
    g("init", "-q", "--initial-branch=master")
    (r / "README.md").write_text("hi\n", encoding="utf-8")
    g("add", "README.md")
    g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    return r


_OPTION_SHAPED = ["--no-checkout", "--force", "-f", "--lock", "--orphan", "-Bmaster", "--detach",
                  "-", "--", "--end-of-options"]
_MALFORMED = ["HEAD --force", "a b", "ma\nster", "", "HEAD..master", "x" * 300, "no-such-branch"]


@pytest.mark.parametrize("bad", _OPTION_SHAPED)
def test_an_option_shaped_base_ref_never_creates_a_worktree(repo, bad):
    """Before the fix git took these as OPTIONS of `worktree add`; the ones git 2.39 honours there
    (--no-checkout, --force/-f, --lock, a bare "--", --end-of-options) created a worktree."""
    plan = workspace.prepare("c1", str(repo), base_ref=bad)
    assert plan.is_worktree is False
    listed = subprocess.run(["git", "worktree", "list"], cwd=str(repo),
                            capture_output=True, text=True).stdout
    assert ".crew-worktrees" not in listed


@pytest.mark.parametrize("bad", _OPTION_SHAPED + _MALFORMED)
def test_a_bad_base_ref_is_refused_with_a_reason_before_touching_the_repo(repo, bad):
    """Refused by the text check / commit resolution — with a base_ref reason, and before
    .gitignore, the worktree dir or a branch is touched (the old path edited .gitignore and made
    .crew-worktrees/ first, then let git fail)."""
    plan = workspace.prepare("c1", str(repo), base_ref=bad)
    assert not (repo / ".gitignore").exists()
    assert not (repo / ".crew-worktrees").exists()
    assert plan.is_worktree is False
    assert "base_ref" in plan.note
    branches = subprocess.run(["git", "branch", "--list", "crew/*"], cwd=str(repo),
                              capture_output=True, text=True).stdout
    assert branches.strip() == ""


def test_no_checkout_injection_does_not_create_an_empty_worktree(repo):
    """The concrete pre-fix behaviour: ``--no-checkout`` became an option and git made a
    worktree with nothing checked out."""
    plan = workspace.prepare("c2", str(repo), base_ref="--no-checkout")
    assert not plan.is_worktree
    assert not (repo / ".crew-worktrees" / "c2" / "README.md").exists()
    assert not (repo / ".crew-worktrees" / "c2").exists()


@pytest.mark.parametrize("good", ["HEAD", "master", "HEAD~0", "HEAD^{commit}"])
def test_ordinary_refs_still_work(repo, good):
    plan = workspace.prepare("c3", str(repo), base_ref=good)
    assert plan.is_worktree, plan.note
    assert (Path(plan.path) / "README.md").exists()
    assert plan.base_ref == good
    workspace.teardown("c3", plan, force=True)


def test_a_full_sha_works(repo):
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True,
                         text=True).stdout.strip()
    plan = workspace.prepare("c4", str(repo), base_ref=sha)
    assert plan.is_worktree, plan.note
    workspace.teardown("c4", plan, force=True)


def test_worktree_add_puts_positionals_after_double_dash(repo, monkeypatch):
    seen = []
    real = workspace._git

    def spy(args, cwd=None, timeout=30.0):
        seen.append(list(args))
        return real(args, cwd=cwd, timeout=timeout)
    monkeypatch.setattr(workspace, "_git", spy)
    plan = workspace.prepare("c6", str(repo), base_ref="HEAD")
    assert plan.is_worktree
    add = next(a for a in seen if a[:2] == ["worktree", "add"])
    dd = add.index("--")
    assert add[dd + 1] == plan.path
    assert len(add[dd + 2]) in (40, 64)          # the RESOLVED commit, not the client's text
    workspace.teardown("c6", plan, force=True)


@pytest.mark.parametrize("base", ["--no-checkout", "-x", "a b"])
def test_is_branch_merged_refuses_option_shaped_refs(repo, base):
    assert workspace.is_branch_merged(str(repo), "master", base=base) is False
    assert workspace.is_branch_merged(str(repo), base, base="HEAD") is False


@pytest.mark.parametrize("bad", ["--no-checkout", "-f", "a b", "HEAD..x"])
def test_api_create_refuses_a_bad_base_ref(bad, tmp_path, monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    import app as appmod
    r = TestClient(appmod.app).post("/api/crew", json={"preset": "x", "goal": "g",
                                                       "base_ref": bad})
    assert r.status_code == 400
    assert "base_ref" in r.json()["error"]
