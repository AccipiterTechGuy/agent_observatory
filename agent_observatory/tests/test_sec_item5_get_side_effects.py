"""Security audit 2026-11-14, item 5 — GET endpoints must not change state.

A GET is never Origin-checked (runtime/request_guard.py): any web page the operator visits can
fire one at 127.0.0.1:8131 through an <img> or a link. So a GET handler must not

  * mint chat files / registry rows for an arbitrary ``addr``
    (``/api/pane/{addr}/tool_calls`` and ``/code_history`` called ``chat_for_pane``);
  * run ``git fetch`` on demand (``/api/update/status?force=true``), nor once per request while
    the remote is unreachable (a failed fetch never refreshed the hourly throttle), nor once per
    concurrent request;
  * run programs a repository supplies when it reads that repository
    (``/api/pane/{addr}/changes`` ran plain ``git status`` / ``git diff`` / ``git log`` in the
    pane's cwd). Each vector below first proves that PLAIN git really runs the repo's program —
    so no test here can pass vacuously — and then that ``changes.for_cwd`` does not.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def _client():
    import app as appmod
    return TestClient(appmod.app)          # no "with": the lifespan never starts


def _get(path, **kw):
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path, **kw)

    return asyncio.run(_go())


def _get_many(path, n):
    """``n`` concurrent GETs through one ASGI app (each handler runs its to_thread work at once)."""
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await asyncio.gather(*(c.get(path) for _ in range(n)))

    return asyncio.run(_go())


# --------------------------------------------------------------------------------------------
# /api/pane/{addr}/tool_calls and /code_history never mint a chat
# --------------------------------------------------------------------------------------------

def _pane(pane_id):
    return {"pane_id": pane_id, "addr": pane_id, "runtime": "claude",
            "command": "claude", "cwd": "/tmp/ws", "created_at": 1.0}


@pytest.fixture
def stores(tmp_path, monkeypatch):
    from observatory import config
    from chat_history import store as ch
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tools")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", True)
    for d in (config.CHAT_HISTORY_DIR, config.CODE_HISTORY_DIR, config.TOOL_CALLS_DIR):
        d.mkdir(parents=True)
    # resolve_pane would ask ptyd; give every addr a full identity so chat_for_pane CAN mint
    monkeypatch.setattr(ch, "resolve_pane", lambda pid: _pane(pid))
    return tmp_path


def _tree(root: Path) -> list:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


@pytest.mark.parametrize("route,empty_key,empty", [
    ("tool_calls", "calls", []),
    ("code_history", "markdown", ""),
])
def test_unknown_pane_get_mints_nothing(stores, route, empty_key, empty):
    before = _tree(stores)
    r = _get(f"/api/pane/paneNEVERSEEN1/{route}")
    assert r.status_code == 200
    body = r.json()
    assert body[empty_key] == empty
    assert body["chat_id"] == ""
    # no chat .md, no pane_registry.json row, no id_registry.json entry
    assert _tree(stores) == before


@pytest.mark.parametrize("route", ["tool_calls", "code_history"])
def test_many_cross_site_gets_leave_the_registry_untouched(stores, route):
    for i in range(5):
        _get(f"/api/pane/evil{i:04d}/{route}", headers={"Origin": "https://evil.example"})
    from chat_history import store as ch
    reg = ch._load_pane_registry()
    assert reg.get("panes", {}) == {}
    assert not list((stores / "chat").glob("*.md"))


def test_known_pane_still_reads_its_records(stores):
    """A pane whose chat exists (minted by the archive sweep) still serves its tool calls."""
    from observatory import config
    from chat_history import store as ch
    info = ch.chat_for_pane(_pane("paneKNOWN0001"))     # the sweep's mint, not the GET's
    chat_id = info["chat_id"]
    (config.TOOL_CALLS_DIR / f"{chat_id}.jsonl").write_text(
        json.dumps({"ts": "t", "tool": "Write", "target": "a.py", "status": "ok"}) + "\n",
        encoding="utf-8")
    (config.CODE_HISTORY_DIR / f"{chat_id}.md").write_text("## Write a.py\n", encoding="utf-8")
    before = _tree(stores)
    d = _get("/api/pane/paneKNOWN0001/tool_calls").json()
    assert d["chat_id"] == chat_id and [c["tool"] for c in d["calls"]] == ["Write"]
    d = _get("/api/pane/paneKNOWN0001/code_history").json()
    assert d["chat_id"] == chat_id and "a.py" in d["markdown"]
    assert _tree(stores) == before


# --------------------------------------------------------------------------------------------
# /api/update/status: never forced, and the fetch throttle holds when the remote is down
# --------------------------------------------------------------------------------------------

def _status():
    from suite_control import gitpull
    return gitpull.RemoteStatus(
        branch="main", detached=False, current_commit="abc1234", current_subject="init",
        remote_commit="abc1234", commits_behind=0, commits_ahead=0, dirty_files=[],
        commit_subjects=[], fetch_ok=True, fetch_error=None, cached=True, checked_at=0.0,
        last_fetch_at=0.0)


@pytest.mark.parametrize("query", ["?force=true", "?force=1", "?force=yes", ""])
def test_get_status_never_forces_a_fetch(monkeypatch, query):
    import api.update as update_api
    calls = []

    def fake(root, **kw):
        calls.append(kw)
        return _status()
    monkeypatch.setattr(update_api.gitpull, "cached_status", fake)
    monkeypatch.setattr(update_api.selfupdate, "read_progress", lambda root: None)
    r = _client().get("/api/update/status" + query)
    assert r.status_code == 200
    assert len(calls) == 1
    assert not calls[0].get("force")
    assert calls[0].get("max_age") == update_api._STATUS_MAX_AGE     # the hourly throttle


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)


@pytest.fixture
def unreachable_origin(tmp_path, monkeypatch):
    """A real checkout whose origin is gone (offline / deleted remote), wired as the suite root,
    with ``git fetch`` counted (the real one still runs and really fails)."""
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    import api.update as update_api
    from suite_control import gitpull
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q")
    (work / "f.txt").write_text("x\n", encoding="utf-8")
    _git(work, "add", "f.txt")
    _git(work, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    _git(work, "remote", "add", "origin", str(tmp_path / "no-such-origin"))
    monkeypatch.setattr(update_api, "_root", lambda: work)
    monkeypatch.setattr(update_api.selfupdate, "read_progress", lambda root: None)
    calls = []
    real = gitpull.fetch

    def counted(root, **kw):
        calls.append(time.monotonic())
        return real(root, **kw)
    monkeypatch.setattr(gitpull, "fetch", counted)
    return work, calls


def test_failed_fetch_is_not_retried_on_every_get(unreachable_origin):
    _work, calls = unreachable_origin
    bodies = [_get("/api/update/status?force=true").json() for _ in range(6)]
    assert len(calls) == 1, f"{len(calls)} git fetches for 6 GETs while the remote was down"
    for b in bodies:                      # every read still says the remote view is unknown
        assert b["ok"] is True and b["unknown"] is True
        assert b["fetch_ok"] is False and b["fetch_error"]


def test_concurrent_gets_share_one_fetch(unreachable_origin, monkeypatch):
    from suite_control import gitpull
    _work, calls = unreachable_origin

    def slow(root, **kw):                 # a slow remote: every GET arrives while it is in flight
        calls.append(time.monotonic())
        time.sleep(0.5)
        return True, None
    monkeypatch.setattr(gitpull, "fetch", slow)
    rs = _get_many("/api/update/status", 6)
    assert all(r.status_code == 200 for r in rs)
    assert len(calls) == 1, f"{len(calls)} concurrent git fetches for 6 concurrent GETs"


def test_throttle_retries_after_the_window_and_force_still_fetches(unreachable_origin):
    from suite_control import gitpull
    work, calls = unreachable_origin
    gitpull.cached_status(work)                                   # attempt 1 (fails)
    gitpull.cached_status(work)                                   # inside the window
    assert len(calls) == 1
    gitpull.cached_status(work, retry_after_failure=0.0)          # the window has passed
    assert len(calls) == 2
    st = gitpull.cached_status(work, force=True)                  # the update pipeline's own
    assert len(calls) == 3 and st.fetch_ok is False and st.cached is False


# --------------------------------------------------------------------------------------------
# /api/pane/{addr}/changes: git in an agent's cwd runs nothing that repository supplies
# --------------------------------------------------------------------------------------------

needs_posix_git = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("git") is None,
    reason="POSIX shell scripts as git drivers; needs git")


def _script(path: Path, marker: Path, body: str = "", rc: int = 0) -> str:
    path.write_text(f"#!/bin/sh\ntouch '{marker}'\n{body}\nexit {rc}\n", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class Hostile:
    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        self.marks = root / "marks"
        self.bins = root / "bin"
        for d in (self.repo, self.marks, self.bins):
            d.mkdir()

    def g(self, *args, cwd=None):
        subprocess.run(["git", *args], cwd=str(cwd or self.repo), check=True, capture_output=True)

    def prog(self, name, body="", rc=0):
        return _script(self.bins / name, self.marks / f"PWN_{name}", body, rc)

    def config(self, text, where=None):
        with open(where or (self.repo / ".git" / "config"), "a", encoding="utf-8") as fh:
            fh.write(text)

    def ran(self):
        return sorted(p.name for p in self.marks.iterdir())

    def reset(self):
        for p in self.marks.iterdir():
            p.unlink()

    def commit_and_touch(self, attrs=None):
        """One committed a.txt (optionally with .gitattributes), then a same-size edit with a
        newer mtime — git must READ the file (and run its clean filter) to see the change."""
        g = self.g
        g("init", "-q")
        (self.repo / "a.txt").write_text("hello\n", encoding="utf-8")
        files = ["a.txt"]
        if attrs:
            (self.repo / ".gitattributes").write_text(attrs, encoding="utf-8")
            files.append(".gitattributes")
        g("add", *files)
        g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
        self.touch()

    def touch(self, path=None):
        path = path or (self.repo / "a.txt")
        path.write_text("world\n", encoding="utf-8")
        st = path.stat()
        os.utime(path, (st.st_atime + 5, st.st_mtime + 5))


def _plain_git_like_before(repo: Path):
    """Exactly what changes.for_cwd ran before the fix: plain git, no hardening."""
    for args in (["rev-parse", "--is-inside-work-tree"], ["rev-parse", "--show-toplevel"],
                 ["status", "--porcelain"], ["diff", "HEAD"], ["log", "-1", "--format=%h %s"]):
        subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                       stdin=subprocess.DEVNULL, timeout=30)


def _v_fsmonitor(h):
    h.commit_and_touch()
    h.config(f"[core]\n\tfsmonitor = {h.prog('fsmonitor')}\n")


def _v_filter_clean(h):
    h.commit_and_touch("a.txt filter=evil\n")
    h.config(f'[filter "evil"]\n\tclean = {h.prog("clean", "cat")}\n\trequired = true\n')


def _v_filter_process(h):
    h.commit_and_touch("a.txt filter=evil\n")
    h.config(f'[filter "evil"]\n\tprocess = {h.prog("process", rc=1)}\n')


def _v_diff_external(h):
    h.commit_and_touch()
    h.config(f"[diff]\n\texternal = {h.prog('external')}\n")


def _v_diff_driver_command(h):
    h.commit_and_touch("a.txt diff=evil\n")
    h.config(f'[diff "evil"]\n\tcommand = {h.prog("diffcmd")}\n')


def _v_textconv(h):
    h.commit_and_touch("a.txt diff=evil\n")
    h.config(f'[diff "evil"]\n\ttextconv = {h.prog("textconv", chr(99) + "at " + chr(34) + "$1" + chr(34))}\n')


def _v_gpg_signature(h):
    h.commit_and_touch()
    repo = h.repo

    def out(*a):
        return subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,
                              text=True).stdout.strip()
    raw = (f"tree {out('rev-parse', 'HEAD^{tree}')}\nparent {out('rev-parse', 'HEAD')}\n"
           "author t <t@t> 1 +0000\ncommitter t <t@t> 1 +0000\n"
           "gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----\n\nsigned\n")
    sha = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
                         input=raw, check=True, capture_output=True, text=True).stdout.strip()
    h.g("update-ref", "HEAD", sha)
    h.config(f"[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {h.prog('gpg')}\n")


def _stale_stat_entry(h):
    """An UNCHANGED tracked file whose mtime moved: plain ``git status`` must refresh its stat
    data and write the index, so the post-index-change hook fires every time. (Relying on the
    commit being "racily clean" made the precondition depend on whether a second boundary fell
    between the commit and the status — it failed now and then under load.)"""
    b = h.repo / "b.txt"
    b.write_text("same\n", encoding="utf-8")
    h.g("add", "b.txt")
    h.g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "b")
    st = b.stat()
    os.utime(b, (st.st_atime + 7, st.st_mtime + 7))


def _v_hook_default_dir(h):
    h.commit_and_touch()
    _stale_stat_entry(h)
    _script(h.repo / ".git" / "hooks" / "post-index-change", h.marks / "PWN_hook")


def _v_hooks_path(h):
    h.commit_and_touch()
    _stale_stat_entry(h)
    hooks = h.root / "hooks"
    hooks.mkdir()
    _script(hooks / "post-index-change", h.marks / "PWN_hookspath")
    h.config(f"[core]\n\thooksPath = {hooks}\n")


def _v_filter_via_include(h):
    h.commit_and_touch("a.txt filter=evil\n")
    inc = h.root / "included.cfg"
    inc.write_text(f'[filter "evil"]\n\tclean = {h.prog("clean_inc", "cat")}\n', encoding="utf-8")
    h.config(f"[include]\n\tpath = {inc}\n")


def _v_filter_in_worktree_config(h):
    h.commit_and_touch("a.txt filter=evil\n")
    h.config("[extensions]\n\tworktreeConfig = true\n[core]\n\trepositoryformatversion = 1\n")
    h.config(f'[filter "evil"]\n\tclean = {h.prog("clean_wt", "cat")}\n',
             where=h.repo / ".git" / "config.worktree")


def _v_filter_odd_name(h):
    h.commit_and_touch('a.txt filter=Ev.il\n')
    h.config(f'[filter "Ev.il"]\n\tclean = {h.prog("clean_odd", "cat")}\n')


def _v_submodule(h):
    sub = h.root / "sub"
    sub.mkdir()
    h.g("init", "-q", cwd=sub)
    (sub / "s.txt").write_text("s\n", encoding="utf-8")
    h.g("add", "s.txt", cwd=sub)
    h.g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "s", cwd=sub)
    h.commit_and_touch()
    h.g("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sm")
    h.g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "sm")
    h.config(f"[core]\n\tfsmonitor = {h.prog('sub_fsmonitor')}\n",
             where=h.repo / ".git" / "modules" / "sm" / "config")
    h.touch(h.repo / "sm" / "s.txt")
    h.touch()


def _promisor(h, kind):
    """A partial clone whose index names a blob it does not have: `git diff HEAD` must fetch it
    from the promisor remote — whose transport the repo's own config chooses."""
    origin = h.root / "origin"
    origin.mkdir()
    h.g("init", "-q", cwd=origin)
    (origin / "a.txt").write_text("hello\n", encoding="utf-8")
    h.g("add", "a.txt", cwd=origin)
    h.g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "o", cwd=origin)
    h.g("config", "uploadpack.allowFilter", "true", cwd=origin)
    h.repo.rmdir()
    subprocess.run(["git", "clone", "-q", "--no-checkout", "--filter=blob:none",
                    f"file://{origin}", str(h.repo)], check=True, capture_output=True)
    h.g("read-tree", "HEAD")
    (h.repo / "a.txt").write_text("world\n", encoding="utf-8")
    if kind == "ext":
        h.g("config", "remote.origin.url", f"ext::{h.prog('ext_transport', rc=1)}")
        h.g("config", "protocol.ext.allow", "always")
    elif kind == "uploadpack":
        h.g("config", "remote.origin.uploadpack", h.prog("uploadpack", rc=1))
    else:
        h.g("config", "remote.origin.url", "ssh://example.invalid/x")
        h.g("config", "core.sshCommand", h.prog("ssh_command", rc=1))


VECTORS = {
    "core.fsmonitor": (_v_fsmonitor, "PWN_fsmonitor"),
    "filter.clean": (_v_filter_clean, "PWN_clean"),
    "filter.process": (_v_filter_process, "PWN_process"),
    "diff.external": (_v_diff_external, "PWN_external"),
    "diff.<driver>.command": (_v_diff_driver_command, "PWN_diffcmd"),
    "diff.<driver>.textconv": (_v_textconv, "PWN_textconv"),
    "log.showSignature+gpg.program": (_v_gpg_signature, "PWN_gpg"),
    "hooks/post-index-change": (_v_hook_default_dir, "PWN_hook"),
    "core.hooksPath": (_v_hooks_path, "PWN_hookspath"),
    "filter via include.path": (_v_filter_via_include, "PWN_clean_inc"),
    "filter in config.worktree": (_v_filter_in_worktree_config, "PWN_clean_wt"),
    "filter with a dotted name": (_v_filter_odd_name, "PWN_clean_odd"),
    "submodule's own fsmonitor": (_v_submodule, "PWN_sub_fsmonitor"),
    "promisor ext:: transport": (lambda h: _promisor(h, "ext"), "PWN_ext_transport"),
    "promisor remote uploadpack": (lambda h: _promisor(h, "uploadpack"), "PWN_uploadpack"),
    "promisor core.sshCommand": (lambda h: _promisor(h, "ssh"), "PWN_ssh_command"),
}


@needs_posix_git
@pytest.mark.parametrize("vector", list(VECTORS))
def test_changes_runs_no_program_the_repo_supplies(tmp_path, vector):
    from observatory import changes as changes_mod
    build, marker = VECTORS[vector]
    h = Hostile(tmp_path)
    build(h)
    _plain_git_like_before(h.repo)                  # precondition: the vector is real
    assert marker in h.ran(), f"plain git did not run {vector}; the test would be vacuous"
    h.reset()
    data = changes_mod.for_cwd(str(h.repo), edits=[])
    assert h.ran() == [], f"changes.for_cwd ran repo-supplied programs: {h.ran()}"
    assert data["ok"] and data["repo"]              # and the panel still works
    if not vector.startswith("promisor"):          # (a promisor's missing blob cannot be diffed)
        assert "a.txt" in [f["path"] for f in data["files"]]
        assert "-hello" in data["diff"] and "+world" in data["diff"]


@needs_posix_git
def test_everything_at_once_and_the_panel_still_reads_right(tmp_path):
    from observatory import changes as changes_mod
    h = Hostile(tmp_path)
    _v_gpg_signature(h)
    (h.repo / ".gitattributes").write_text("a.txt filter=evil diff=evil\n", encoding="utf-8")
    h.config(f"[core]\n\tfsmonitor = {h.prog('fsmonitor')}\n\tpager = {h.prog('pager')}\n"
             f'[filter "evil"]\n\tclean = {h.prog("clean", "cat")}\n'
             f'\tsmudge = {h.prog("smudge", "cat")}\n\trequired = true\n'
             f'[diff "evil"]\n\ttextconv = {h.prog("textconv")}\n\tcommand = {h.prog("diffcmd")}\n'
             f"[diff]\n\texternal = {h.prog('external')}\n")
    _script(h.repo / ".git" / "hooks" / "post-index-change", h.marks / "PWN_hook")
    data = changes_mod.for_cwd(str(h.repo), edits=[])
    assert h.ran() == []
    assert data["ok"] and data["repo"]
    assert sorted(f["path"] for f in data["files"]) == [".gitattributes", "a.txt"]
    assert "-hello" in data["diff"] and "+world" in data["diff"]
    assert data["head"].endswith("signed")


@needs_posix_git
def test_a_filter_name_that_cannot_be_neutralized_fails_closed(tmp_path):
    """git splits ``-c`` at the first '=', so a driver named 'a=b' cannot be blanked — the repo is
    then not read at all (the panel hides) rather than read with that filter live."""
    from observatory import changes as changes_mod
    h = Hostile(tmp_path)
    h.commit_and_touch("a.txt filter=a=b\n")
    h.config(f'[filter "a=b"]\n\tclean = {h.prog("clean_eq", "cat")}\n')
    _plain_git_like_before(h.repo)
    assert "PWN_clean_eq" in h.ran()
    h.reset()
    data = changes_mod.for_cwd(str(h.repo), edits=[])
    assert h.ran() == []
    assert data["ok"] is False and data["repo"] is True and data["files"] == []


@needs_posix_git
def test_changes_route_runs_no_program_the_repo_supplies(tmp_path, monkeypatch):
    """The real route, fired cross-site (a GET passes the request guard with any Origin)."""
    import api.pane_live as pane_live
    h = Hostile(tmp_path)
    _v_filter_clean(h)
    with open(h.repo / ".git" / "config", "a", encoding="utf-8") as fh:
        fh.write(f"[core]\n\tfsmonitor = {h.prog('fsmonitor')}\n")
    monkeypatch.setattr(pane_live.holo_terminal, "pane_pid", lambda addr: 4242)
    monkeypatch.setattr(pane_live.transcript_mod, "cwd_for_addr", lambda addr, pid: str(h.repo))
    r = _get("/api/pane/anypane/changes", headers={"Origin": "https://evil.example"})
    assert r.status_code == 200
    assert r.json()["repo"] is True and "+world" in r.json()["diff"]
    assert h.ran() == []


def test_changes_git_argv_is_hardened(tmp_path, monkeypatch):
    """Every git call carries the hardening, whatever the subcommand (argv contract)."""
    from observatory import changes as changes_mod
    seen = []

    class _P:
        returncode = 0
        stdout = ""

    def fake_run(argv, **kw):
        seen.append((list(argv), kw.get("env"), kw.get("stdin")))
        p = _P()
        if "--is-inside-work-tree" in argv:
            p.stdout = "true\n"
        if "config" in argv:
            p.returncode = 1                       # no filter drivers configured
        return p
    monkeypatch.setattr(changes_mod.subprocess, "run", fake_run)
    changes_mod.for_cwd(str(tmp_path), edits=[])
    subs = {a[a.index(str(tmp_path)) + 1] for a, _e, _s in seen}
    assert subs == {"rev-parse", "config", "status", "diff", "log"}
    for argv, env, stdin in seen:
        assert argv[0] == "git"
        assert "--no-optional-locks" in argv and "--no-pager" in argv
        for kv in ("core.fsmonitor=", f"core.hooksPath={os.devnull}", "log.showSignature=false",
                   "safe.bareRepository=explicit"):
            assert argv[argv.index(kv) - 1] == "-c", (kv, argv)
        if "diff" in argv:
            assert {"--no-ext-diff", "--no-textconv", "--ignore-submodules=all"} <= set(argv)
        if "status" in argv:
            assert "--ignore-submodules=all" in argv
        if "log" in argv:
            assert "--no-show-signature" in argv
        assert env["GIT_NO_LAZY_FETCH"] == "1" and env["GIT_ALLOW_PROTOCOL"] == ""
        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert stdin is subprocess.DEVNULL


# --------------------------------------------------------------------------------------------
# /api/train/worktrees (found in the GET review): the same git-in-an-agent-repo shape as
# /changes — `git status` in every kept train worktree — plus `du` per worktree, rebuilt by
# every concurrent GET.
# --------------------------------------------------------------------------------------------

@pytest.fixture
def train_repo(tmp_path, monkeypatch):
    if shutil.which("git") is None or sys.platform == "win32":
        pytest.skip("needs git + POSIX shell drivers")
    from conveyor_engine import worktrees as wt
    h = Hostile(tmp_path)
    h.g("init", "-q", "-b", "main")
    (h.repo / "a.txt").write_text("hello\n", encoding="utf-8")
    (h.repo / ".gitattributes").write_text("a.txt filter=evil\n", encoding="utf-8")
    h.g("add", "a.txt", ".gitattributes")
    h.g("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "init")
    runs_dir = tmp_path / "train_runs"
    runs_dir.mkdir()
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(runs_dir))
    monkeypatch.setattr(wt, "_known_repos", lambda: [str(h.repo.resolve())])
    wt._list_cache.update(at=0.0, rows=None)
    yield h
    wt._list_cache.update(at=0.0, rows=None)


def _train_worktree(h, run_id):
    path = h.repo / ".train-worktrees" / run_id
    h.g("worktree", "add", "-q", "-b", f"train/{run_id}", str(path))
    return path


def test_train_worktrees_listing_runs_no_program_the_repo_supplies(train_repo):
    h = train_repo
    path = _train_worktree(h, "2026-11-14_9001")
    h.config(f"[core]\n\tfsmonitor = {h.prog('fsmonitor')}\n"
             f'[filter "evil"]\n\tclean = {h.prog("clean", "cat")}\n')
    h.touch(path / "a.txt")
    subprocess.run(["git", "-C", str(path), "status", "--porcelain"], capture_output=True)
    assert {"PWN_fsmonitor", "PWN_clean"} <= set(h.ran()), "precondition: plain git runs them"
    h.reset()
    d = _client().get("/api/train/worktrees", headers={"Origin": "https://evil.example"}).json()
    assert h.ran() == [], f"the GET ran repo-supplied programs: {h.ran()}"
    [row] = d["worktrees"]
    assert row["changed"] == 1 and row["changes"] == [" M a.txt"]


def test_concurrent_worktree_listings_share_one_rebuild(train_repo, monkeypatch):
    from conveyor_engine import worktrees as wt
    _train_worktree(train_repo, "2026-11-14_9002")
    sizes = []

    def slow_du(path):                    # `du` over a big worktree takes a while
        sizes.append(path)
        time.sleep(0.5)
        return 1
    monkeypatch.setattr(wt, "_size_bytes", slow_du)
    rs = _get_many("/api/train/worktrees", 6)
    assert all(r.status_code == 200 and len(r.json()["worktrees"]) == 1 for r in rs)
    assert len(sizes) == 1, f"{len(sizes)} rebuilds (du runs) for 6 concurrent GETs"


def test_a_worktree_with_submodules_is_never_reported_clean(train_repo):
    """Submodules are not descended into any more (their own config could run programs), so their
    changes are unknown — the delete-safety check must not take that as clean."""
    from conveyor_engine import worktrees as wt
    path = _train_worktree(train_repo, "2026-11-14_9003")
    (path / ".gitmodules").write_text('[submodule "x"]\n\tpath = x\n\turl = ./x\n', encoding="utf-8")
    assert "?? <submodules not inspected>" in wt._changes(str(path))
