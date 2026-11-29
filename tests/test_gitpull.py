"""suite_control.gitpull tests — real git fixture repo + bare remote (train card: self-update).

Every scenario in the card's acceptance gate is exercised against ACTUAL git plumbing (a
throwaway bare "origin" + a working clone under tmp_path), not mocks: clean N-behind fast-
forwards, a dirty tree refuses with the exact files, diverged local history refuses with the
exact commits, a detached checkout refuses, the network-throttled cache only fetches at most
once per window, and a dead remote is reported honestly rather than raised.

The final test turns the acceptance gate's own grep hint ("no stash/reset/checkout in the
update path") into an executable check over the update-path source files.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from suite_control import gitpull

pytestmark = pytest.mark.skipif(
    subprocess.run(["git", "--version"], capture_output=True).returncode != 0,
    reason="git not on PATH",
)


def _git(args: list[str], cwd: Path, **kwargs) -> subprocess.CompletedProcess:
    result = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, **kwargs)
    assert result.returncode == 0, f"git {args} failed: {result.stderr}"
    return result


def _commit(cwd: Path, filename: str, content: str, message: str) -> None:
    (cwd / filename).write_text(content, encoding="utf-8")
    _git(["add", filename], cwd)
    _git(["commit", "-m", message], cwd)


@pytest.fixture
def repo(tmp_path):
    """A bare ``origin`` + a working clone, both under tmp_path, with one shared commit."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    _git(["init", "--quiet", "--bare", "-b", "main", str(origin)], tmp_path)
    _git(["clone", "--quiet", str(origin), str(work)], tmp_path)
    _git(["config", "user.email", "test@example.com"], work)
    _git(["config", "user.name", "Test"], work)
    # Mirror the real repo's .gitignore entry for gitpull's own status-cache dir (created
    # under `root` itself the moment cached_status runs) — otherwise the cache it writes
    # would show up as untracked "dirty" content on the very next status check.
    (work / ".gitignore").write_text(".suite_install_logs/\n", encoding="utf-8")
    (work / "a.txt").write_text("1\n", encoding="utf-8")
    _git(["add", "a.txt", ".gitignore"], work)
    _git(["commit", "-m", "initial"], work)
    _git(["push", "--quiet", "origin", "main"], work)
    return work, origin


def _push_upstream_commit(origin: Path, tmp_path: Path, *, filename: str, content: str, message: str) -> None:
    """Simulate someone ELSE pushing to origin — a fresh clone, commit, push, discard."""
    other = tmp_path / f"other-{filename}"
    _git(["clone", "--quiet", str(origin), str(other)], tmp_path)
    _git(["config", "user.email", "test@example.com"], other)
    _git(["config", "user.name", "Test"], other)
    _commit(other, filename, content, message)
    _git(["push", "--quiet", "origin", "HEAD:main"], other)


def test_up_to_date_no_behind(repo):
    work, _origin = repo
    status = gitpull.cached_status(work, force=True)
    assert status.commits_behind == 0
    assert status.commits_ahead == 0
    assert status.dirty is False
    assert status.diverged is False
    assert status.fetch_ok is True


def test_clean_n_behind_fast_forwards(repo, tmp_path):
    work, origin = repo
    _push_upstream_commit(origin, tmp_path, filename="b.txt", content="2\n", message="second")
    _push_upstream_commit(origin, tmp_path, filename="c.txt", content="3\n", message="third")

    status = gitpull.cached_status(work, force=True)
    assert status.commits_behind == 2
    assert len(status.commit_subjects) == 2
    assert any("third" in s for s in status.commit_subjects)

    pre = gitpull.preflight(status)
    assert pre.ok, pre.reasons

    ok, message = gitpull.fast_forward(work, status.branch)
    assert ok, message

    after = gitpull.compute_status(work)
    assert after.commits_behind == 0
    assert (work / "b.txt").exists() and (work / "c.txt").exists()


def test_dirty_tree_preflight_refuses_with_files(repo, tmp_path):
    work, origin = repo
    _push_upstream_commit(origin, tmp_path, filename="b.txt", content="2\n", message="second")
    (work / "a.txt").write_text("locally modified\n", encoding="utf-8")

    status = gitpull.cached_status(work, force=True)
    assert status.dirty is True
    assert "a.txt" in status.dirty_files[0]

    pre = gitpull.preflight(status)
    assert not pre.ok
    assert any("a.txt" in reason for reason in pre.reasons)
    # repo left byte-identical: preflight itself never mutates
    assert gitpull.is_dirty(work) == status.dirty_files


def test_diverged_local_commit_preflight_refuses(repo, tmp_path):
    work, origin = repo
    _push_upstream_commit(origin, tmp_path, filename="b.txt", content="2\n", message="upstream second")
    _commit(work, "local.txt", "mine\n", "local-only commit")

    status = gitpull.cached_status(work, force=True)
    assert status.commits_ahead == 1
    assert status.commits_behind == 1
    assert status.diverged is True

    pre = gitpull.preflight(status)
    assert not pre.ok
    assert any("cannot fast-forward" in reason for reason in pre.reasons)

    # a diverged tree must never be silently ff'd
    ok, _ = gitpull.fast_forward(work, status.branch)
    assert ok is False
    # local commit is still there — nothing was discarded
    log = _git(["log", "--format=%s", "-1"], work)
    assert log.stdout.strip() == "local-only commit"


def test_ahead_only_local_commit_preflight_refuses(repo):
    """A clean, non-behind checkout with an unpushed local commit still refuses — the
    card's rule ("local commits that diverge from origin stay a manual act") applies even
    when there is nothing new to pull, not only when a fast-forward would fail outright."""
    work, _origin = repo
    _commit(work, "local.txt", "mine\n", "local-only commit")

    status = gitpull.cached_status(work, force=True)
    assert status.commits_ahead == 1
    assert status.commits_behind == 0
    assert status.dirty is False
    assert status.diverged is True
    assert status.local_only_subjects and "local-only commit" in status.local_only_subjects[0]

    pre = gitpull.preflight(status)
    assert not pre.ok
    assert any("not pushed to origin" in reason and "local-only commit" in reason
               for reason in pre.reasons)


def test_detached_head_preflight_refuses(repo):
    work, _origin = repo
    head = _git(["rev-parse", "HEAD"], work).stdout.strip()
    _git(["checkout", "--quiet", head], work)  # detach — TEST setup only, never in gitpull.py itself

    status = gitpull.compute_status(work)
    assert status.detached is True

    pre = gitpull.preflight(status)
    assert not pre.ok
    assert any("detached" in reason for reason in pre.reasons)


def test_cached_status_throttles_fetch(repo, monkeypatch):
    work, _origin = repo
    calls = []
    real_fetch = gitpull.fetch

    def counted_fetch(root, **kwargs):
        calls.append(root)
        return real_fetch(root, **kwargs)

    monkeypatch.setattr(gitpull, "fetch", counted_fetch)

    first = gitpull.cached_status(work, force=True, max_age=3600.0)
    assert len(calls) == 1
    assert first.cached is False

    second = gitpull.cached_status(work, force=False, max_age=3600.0)
    assert len(calls) == 1, "within max_age, cached_status must not fetch again"
    assert second.cached is True

    third = gitpull.cached_status(work, force=True, max_age=3600.0)
    assert len(calls) == 2, "force=True must always fetch regardless of cache age"

    fourth = gitpull.cached_status(work, force=False, max_age=0.0)
    assert len(calls) == 3, "an expired cache (max_age=0) must fetch again"


def test_fetch_failure_reported_honestly_not_raised(repo):
    work, origin = repo
    import shutil
    shutil.rmtree(origin)  # origin now unreachable — simulates network-down

    status = gitpull.cached_status(work, force=True)
    assert status.fetch_ok is False
    assert status.fetch_error  # non-empty, surfaced rather than swallowed
    # the LOCAL commit/branch info must still be honest even though the network failed
    assert status.current_commit


def test_no_silent_git_operations_in_update_path():
    """The acceptance gate's own hint, made executable: no stash/reset/checkout literal
    anywhere the update pipeline actually invokes git."""
    import re
    root = Path(__file__).resolve().parents[1]
    forbidden = re.compile(r"""["'](stash|reset|checkout)["']""")
    for relative in ("suite_control/gitpull.py", "suite_control/selfupdate.py",
                      "agent_observatory/api/update.py", "suitectl.py"):
        text = (root / relative).read_text(encoding="utf-8")
        hits = forbidden.findall(text)
        assert not hits, f"{relative} contains a forbidden git literal: {hits}"
