"""Read-only git working-tree changes (the "Modified code" panel)."""
from __future__ import annotations

import subprocess

from observatory import changes


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_changes_for_cwd_reports_working_diff(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    (repo / "a.txt").write_text("one\ntwo\n", encoding="utf-8")     # modify after commit

    d = changes.for_cwd(str(repo))
    assert d["ok"] is True and d["repo"] is True
    assert any(f["path"] == "a.txt" for f in d["files"])
    assert "two" in d["diff"] and d["diff"].lstrip().startswith("diff --git")
    assert d["head"]   # last commit shown


def test_changes_not_a_repo(tmp_path):
    d = changes.for_cwd(str(tmp_path))
    assert d["ok"] is True and d["repo"] is False and d["files"] == []


def test_changes_none_cwd():
    d = changes.for_cwd(None)
    assert d["ok"] is False and d["repo"] is False


def test_changes_scoped_to_one_agents_edits(tmp_path):
    """edits=[...] restricts diff + status to exactly those paths (per-session view)."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q")
    for name in ("mine.txt", "theirs.txt"):
        (repo / name).write_text("base\n", encoding="utf-8")
        _git(repo, "add", name)
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    # two agents each modify a different file in the SAME work tree
    (repo / "mine.txt").write_text("base\nMINE\n", encoding="utf-8")
    (repo / "theirs.txt").write_text("base\nTHEIRS\n", encoding="utf-8")

    # unscoped: sees BOTH (the old "shared" behaviour)
    full = changes.for_cwd(str(repo))
    assert full["scoped"] is False
    assert {f["path"] for f in full["files"]} == {"mine.txt", "theirs.txt"}

    # scoped to this agent's edits: ONLY mine.txt, annotated with its edit count
    mine = changes.for_cwd(str(repo), edits=[{"path": str(repo / "mine.txt"), "count": 2}])
    assert mine["scoped"] is True and mine["edited_total"] == 1
    assert [f["path"] for f in mine["files"]] == ["mine.txt"]
    assert mine["files"][0]["edits"] == 2
    assert "MINE" in mine["diff"] and "THEIRS" not in mine["diff"]
