"""conveyor_engine T2b — the engine's HANDS: worktree, run dirs, transport seam.

All offline unless noted: tmp git repos for :mod:`conveyor_engine.workspace`, a tmp
``OBSERVATORY_TRAIN_RUNS_DIR`` for :mod:`conveyor_engine.runs`, and a ``DryRunTransport`` for
the full 3-role departure (zero ptyd). Exactly ONE test drives a REAL ptyd pane — a PLAIN
BASH session (never an LLM) — and SKIPS cleanly if ptyd :8032 is down. No LLM agent is spawned
anywhere in this file.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from observatory import config, normalize, ptyd_client
from conveyor_engine import panes, runs, workspace


# ------------------------------------------------------------------ git helpers
def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8")


def _init_git_repo(path):
    """A real tmp git repo with one commit (HEAD exists so a worktree can hang off it)."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "t@train.test")
    _git(path, "config", "user.name", "train test")
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "seed")
    return path


# ================================================================ workspace.prepare
def test_prepare_on_git_repo_makes_train_worktree_off_head(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    plan = workspace.prepare("2026-07-05_0001", str(repo))
    try:
        assert plan.is_worktree
        assert plan.branch == "train/2026-07-05_0001"        # train's OWN prefix
        assert plan.repo_root == str(repo)
        # the worktree lives under .train-worktrees/, NEVER .crew-worktrees/
        assert Path(plan.path).parts[-2:] == (".train-worktrees", "2026-07-05_0001")
        assert ".crew-worktrees" not in plan.path
        # it is a real checkout on the train branch, off the repo HEAD
        assert _git(plan.path, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == plan.branch
        assert _git(plan.path, "rev-parse", "HEAD").stdout.strip() == head
    finally:
        workspace.teardown(plan)


def test_prepare_git_inits_empty_folder_in_place(tmp_path):
    empty = tmp_path / "brand_new"
    empty.mkdir()
    assert not (empty / ".git").exists()
    plan = workspace.prepare("2026-07-05_0002", str(empty))
    try:
        assert (empty / ".git").is_dir()                     # git-inited IN PLACE (Holy launch rule)
        assert plan.is_worktree and plan.branch == "train/2026-07-05_0002"
        assert plan.repo_root == str(empty)
    finally:
        workspace.teardown(plan)


def test_prepare_nested_plain_dir_inits_child_parent_untouched(tmp_path):
    parent = _init_git_repo(tmp_path / "parent")
    child = parent / "sub" / "leaf"
    child.mkdir(parents=True)                                # a PLAIN folder nested in the repo
    (child / "game.py").write_text("print('hi')\n", encoding="utf-8")  # real content in the target
    parent_head_before = _git(parent, "rev-parse", "HEAD").stdout.strip()
    parent_status_before = _git(parent, "status", "--porcelain").stdout
    assert parent_status_before == "?? sub/\n"               # the target is untracked in the parent

    plan = workspace.prepare("2026-07-05_0003", str(child))
    try:
        # the CHILD gets its own .git — never the parent (Holy launch rule)
        assert (child / ".git").is_dir()
        assert plan.repo_root == str(child)
        assert plan.is_worktree
        # the parent repo is UNCHANGED by the child's git-init: same HEAD, same porcelain
        # status (still just the untracked target dir — git-init didn't stage/commit into the
        # parent or recurse into the nested repo), .git still a dir.
        assert _git(parent, "rev-parse", "HEAD").stdout.strip() == parent_head_before
        assert _git(parent, "status", "--porcelain").stdout == parent_status_before
        assert (parent / ".git").is_dir()
        # the parent never registered a worktree (the tree hangs off the child)
        assert ".train-worktrees" not in _git(parent, "worktree", "list").stdout
        # the child's own commit captured the pre-existing content, so the worktree has it
        assert (Path(plan.path) / "game.py").is_file()
    finally:
        workspace.teardown(plan)


def test_prepare_missing_target_degrades_no_worktree(tmp_path):
    plan = workspace.prepare("2026-07-05_0004", str(tmp_path / "does_not_exist"))
    assert not plan.is_worktree
    assert "not a directory" in plan.note


def test_teardown_removes_worktree_keeps_branch(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    plan = workspace.prepare("2026-07-05_0005", str(repo))
    assert plan.is_worktree
    out = workspace.teardown(plan)                           # keep_branch=True by default
    assert out["ok"] and out["removed"] and out["branch_kept"]
    # worktree gone from git's registry, but the branch survives for the supervisor
    assert plan.path not in _git(repo, "worktree", "list").stdout
    assert _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{plan.branch}").returncode == 0


def test_teardown_refuses_dirty_worktree(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    plan = workspace.prepare("2026-07-05_0006", str(repo))
    (Path(plan.path) / "scratch.txt").write_text("uncommitted\n", encoding="utf-8")
    out = workspace.teardown(plan)                           # not forced
    assert out["skipped_dirty"] and not out["removed"]
    workspace.teardown(plan, force=True)                     # cleanup


def test_prepare_adds_gitignore_entry_once(tmp_path):
    repo = _init_git_repo(tmp_path / "repo")
    p1 = workspace.prepare("2026-07-05_0007", str(repo))
    p2 = workspace.prepare("2026-07-05_0008", str(repo))
    try:
        gi = (repo / ".gitignore").read_text(encoding="utf-8")
        assert gi.split("\n").count(".train-worktrees/") == 1   # added, and only once
    finally:
        workspace.teardown(p1)
        workspace.teardown(p2)


# ==================================================================== runs (manifest)
@pytest.fixture
def runs_root(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_RUNS_DIR", str(tmp_path / "train_runs"))
    return tmp_path / "train_runs"


def test_run_id_numbering_increments(runs_root):
    first = runs.new_run_id()                                # RESERVES its dir (lanes: exclusive)
    assert first.endswith("_0001")
    runs.prepare_run(first, card_slug="c1", workspace="/tmp/ws1")
    assert runs.new_run_id().endswith("_0002")               # the next free number today


def test_run_json_round_trips(runs_root):
    rid = runs.new_run_id()
    loadout = {"SU": {"agent": "claude", "model": "opus", "effort": "high"}}
    runs.prepare_run(rid, card_slug="snake", workspace="/tmp/wt", roles=loadout, status="departing")
    data = runs.read_run(rid)
    assert data["run_id"] == rid
    assert data["card_slug"] == "snake"
    assert data["workspace"] == "/tmp/wt"
    assert data["roles"] == loadout
    assert data["status"] == "departing"
    assert data["created_at"] and data["updated_at"]
    # status update preserves created_at, refreshes the rest
    created = data["created_at"]
    runs.set_status(rid, "shipped")
    again = runs.read_run(rid)
    assert again["status"] == "shipped" and again["created_at"] == created


def test_bin_scripts_append_log_parsed_by_normalize(runs_root):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/tmp/ws")
    bindir = runs.run_dir(rid) / "bin"
    # each role runs its own generated wrapper from a fresh shell (context is baked in)
    subprocess.run([str(bindir / "coder"), "join"], check=True)
    subprocess.run([str(bindir / "coder"), "log", "wrote the thing"], check=True)
    subprocess.run([str(bindir / "auditor"), "verdict", "PASS", "looks good"], check=True)

    idx = normalize.index_log_md(runs.log_path(rid))
    roles = [e["role"] for e in idx["entries"]]
    texts = [e["text"] for e in idx["entries"]]
    assert "coder" in roles and "auditor" in roles
    assert any("wrote the thing" in t for t in texts)
    assert idx["latest_verdict"] and idx["latest_verdict"]["kind"] == "PASS"


def test_engine_side_append_log_also_parses(runs_root):
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/tmp/ws")
    runs.append_log(rid, "conveyor", "system", "departed")
    idx = normalize.index_log_md(runs.log_path(rid))
    assert any(e["text"] == "departed" and e["role"] == "system" for e in idx["entries"])


# ============================================== T4b: run.json panes (autoclose ownership)
def test_run_json_panes_round_trip_and_survive_status_updates(runs_root):
    """``set_panes`` records ids, merges partial updates, and SURVIVES a later ``set_status``
    (the T4b gap: ``write_run_json`` used to reconstruct a fixed field set that dropped any
    key it didn't know about — a status change after departure would have silently erased the
    ownership record the autoclose check depends on)."""
    rid = runs.new_run_id()
    runs.prepare_run(rid, card_slug="c", workspace="/tmp/ws")
    assert runs.get_panes(rid) == {}                          # nothing recorded yet
    runs.set_panes(rid, {"SU": "sid-su", "CO": "sid-co"})
    assert runs.get_panes(rid) == {"SU": "sid-su", "CO": "sid-co"}
    runs.set_panes(rid, {"AU": "sid-au"})                      # merges, doesn't clobber
    assert runs.get_panes(rid) == {"SU": "sid-su", "CO": "sid-co", "AU": "sid-au"}
    runs.set_status(rid, "shipped")                            # must NOT drop the panes map
    assert runs.get_panes(rid) == {"SU": "sid-su", "CO": "sid-co", "AU": "sid-au"}
    assert runs.read_run(rid)["status"] == "shipped"


def test_run_json_get_panes_missing_key_degrades_to_empty(runs_root):
    """An old run.json written before T4b has no ``panes`` key at all — must never crash."""
    rid = runs.new_run_id()
    p = runs.run_json_path(rid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"run_id": "%s", "card_slug": "c", "workspace": "/tmp/ws", '
                 '"roles": {}, "status": "shipped", "created_at": "x", "updated_at": "x"}'
                 % rid, encoding="utf-8")
    assert runs.get_panes(rid) == {}
    assert runs.set_panes(rid, {"CO": "sid-co"}) is not None
    assert runs.get_panes(rid) == {"CO": "sid-co"}


# ============================================== SETUP SEQUENCE (table-driven from real cfg)
# The card's sealed loadout -> exactly the setup lines the board preview shows; auto = OMIT.
@pytest.mark.parametrize("entry, expected", [
    ({"agent": "claude", "model": "opus",   "effort": "high"}, ["/model opus", "/effort high"]),
    ({"agent": "claude", "model": "sonnet", "effort": "auto"}, ["/model sonnet"]),
    ({"agent": "codex",  "model": "auto",   "effort": "auto"}, []),
    ({"agent": "hermes", "model": "auto",   "effort": "auto"}, []),   # empty template
])
def test_resolve_setup_lines_from_real_config(entry, expected):
    assert panes.resolve_setup_lines(entry) == expected


def test_launch_sequence_line_matches_board_preview():
    assert (panes.launch_sequence_line("SU", {"agent": "claude", "model": "opus", "effort": "high"})
            == "SU · claude → /model opus → /effort high → brief")
    assert (panes.launch_sequence_line("AU", {"agent": "codex", "model": "auto", "effort": "auto"})
            == "AU · codex → brief")


# ======================================================== DryRunTransport 3-role departure
def _sealed_card():
    """A sealed card with the recipe loadout: SU opus·high · CO sonnet·auto · AU codex auto·auto."""
    return {
        "slug": "snake-game",
        "title": "Snake game",
        "sealed": True,
        "repo_path": "~/train_test_snake",
        "loadout": {
            "SU": {"agent": "claude", "model": "opus",   "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex",  "model": "auto",   "effort": "auto"},
        },
    }


def test_dry_run_departure_transcript_order_cwd_and_auto_omission():
    card = _sealed_card()
    run = {"run_id": "2026-07-05_0001", "workspace": "/home/x/.train-worktrees/2026-07-05_0001",
           "branch": "train/2026-07-05_0001"}
    t = panes.DryRunTransport()
    handles = panes.depart_panes(card, run, t)

    # 3 real handles, roles in the fixed SU → CO → AU order
    assert [h.role for h in handles] == ["SU", "CO", "AU"]
    spawns = [r for r in t.records if r["kind"] == "spawn"]
    assert [s["role"] for s in spawns] == ["SU", "CO", "AU"]
    # every spawn cwd is the run worktree, argv is the sealed runtime's crew argv
    assert all(s["cwd"] == run["workspace"] for s in spawns)
    assert spawns[0]["argv"] == list(config.CREW_RUNTIMES["claude"])
    assert spawns[2]["argv"] == list(config.CREW_RUNTIMES["codex"])

    # auto-omission: SU sends 2 setup lines, CO 1, AU 0 — each then exactly one brief
    def sends(role, kind):
        return [r for r in t.records if r["kind"] == "send" and r["role"] == role
                and r.get("send_kind") == kind]
    assert [s["text"] for s in sends("SU", "setup")] == ["/model opus", "/effort high"]
    assert [s["text"] for s in sends("CO", "setup")] == ["/model sonnet"]
    assert sends("AU", "setup") == []
    assert len(sends("SU", "brief")) == len(sends("CO", "brief")) == len(sends("AU", "brief")) == 1

    # order per role is always spawn → boot gate (T4a.3) → setup(s) → brief
    su_seq = [(r["kind"], r.get("send_kind")) for r in t.records if r["role"] == "SU"]
    assert su_seq == [("spawn", None), ("wait_ready", None),
                      ("send", "setup"), ("send", "setup"), ("send", "brief")]

    # the rendered transcript reads EXACTLY like the board's launch-sequence preview
    assert t.launch_sequence() == [
        "SU · claude → /model opus → /effort high → brief",
        "CO · claude → /model sonnet → brief",
        "AU · codex → brief",
    ]


def test_dry_run_briefing_carries_role_job_where():
    card = _sealed_card()
    run = {"run_id": "2026-07-05_0001", "workspace": "/tmp/wt", "branch": "train/2026-07-05_0001"}
    t = panes.DryRunTransport()
    panes.depart_panes(card, run, t)
    su_brief = next(r for r in t.records
                    if r["kind"] == "send" and r["role"] == "SU" and r.get("send_kind") == "brief")
    text = su_brief["text"]
    assert "Supervisor" in text and "Snake game" in text and "/tmp/wt" in text


# ============================================================ ONE live ptyd round-trip (bash)
# `live_suite` rides WITH the skipif, so the lane and the runtime skip can
# never disagree: a test that needs a live suite declares it exactly once.
_needs_ptyd = pytest.mark.skipif(
    # The reason string said ":8032" — V1 — while the probe has always used config's
    # PTYD_BASE. A stale literal in a skip reason is how an operator concludes the wrong
    # daemon was tested; report the address actually probed.
    not ptyd_client.health().get("ok"), reason=f"ptyd {config.PTYD_BASE} not reachable"
)


def requires_ptyd(fn):
    """Both marks, applied together — `pytest.mark.live_suite(_needs_ptyd)` does NOT
    compose them; it makes the skipif an ARGUMENT of live_suite and the skip is lost,
    which turned a clean skip into a real failure with the suite down."""
    return _needs_ptyd(pytest.mark.live_suite(fn))



@requires_ptyd
def test_live_transport_bash_roundtrip(tmp_path):
    """LiveTransport spawns a PLAIN BASH session, sends a line, reads it back, force-DELETEs.

    The ONLY live-pane test — no LLM is ever spawned. Proves the real ptyd spawn → send
    (Ink-safe recipe) → capture → DELETE surface end-to-end, safely."""
    t = panes.LiveTransport()
    handle = t.spawn(role="TEST", runtime="bash", cwd=str(tmp_path))
    assert handle is not None and handle.session_id
    try:
        time.sleep(0.6)                                      # let bash reach its prompt
        r = t.send(handle, "echo train-ok")
        assert r.get("ok"), r
        time.sleep(1.0)
        tail = t.read_tail(handle, lines=40)
        assert "train-ok" in tail, f"round-trip output missing; tail=\n{tail}"
    finally:
        t.close(handle)                                      # targeted DELETE /sessions/<id>?force=1
    time.sleep(0.5)
    from observatory import holo_terminal
    live_ids = {p["pane_id"] for p in holo_terminal.list_panes()}
    assert handle.session_id not in live_ids                 # the force-DELETE really closed it


# ------------------------------------------------- T4a.3 — boot gate before setup lines

def test_wait_ready_precedes_setup_sends():
    """T4a.3: every role's departure records wait_ready BETWEEN spawn and the first setup
    send (live lesson: a booting pane ate the first /model line — wrong model silently)."""
    card = {
        "loadout": {
            "SU": {"agent": "claude", "model": "opus", "effort": "high"},
            "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
            "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
        }
    }
    run = {"run_id": "2026-07-06_9100", "workspace": "/tmp/x", "branch": "train/x"}
    t = panes.DryRunTransport()
    panes.depart_panes(card, run, t)
    for role in ("SU", "CO", "AU"):
        kinds = [r["kind"] for r in t.records if r.get("role") == role]
        assert kinds[0] == "spawn"
        assert kinds[1] == "wait_ready", f"{role}: wait_ready must directly follow spawn ({kinds})"
        # every send for this role comes after the boot gate
        first_send = kinds.index("send") if "send" in kinds else None
        assert first_send is not None and first_send > kinds.index("wait_ready")


# ---------------------------------- double-/model fix — settle BEFORE the setup echo test
def _fake_setup_send(monkeypatch, *, echo: bool):
    """A LiveTransport whose _send_line is counted, wait_ready is instant, _echo_landed=echo."""
    t = panes.LiveTransport()
    handle = panes.PaneHandle(role="CO", runtime="claude", session_id="s1", cwd="/x")
    order: list = []
    monkeypatch.setattr(panes, "_send_line",
                        lambda sid, text, runtime="": order.append(("send", text)) or {"ok": True})
    monkeypatch.setattr(t, "wait_ready", lambda h, **k: order.append(("settle", None)) or True)
    monkeypatch.setattr(t, "_echo_landed", lambda h, txt, **k: order.append(("echo", None)) or echo)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    return t, handle, order


def test_setup_send_settles_before_echo_and_sends_once_when_echo_lands(monkeypatch):
    """The fix: a setup send SETTLES the pane, THEN runs the echo test — and when the echo is
    present, the line goes out EXACTLY ONCE (no spurious resend = no double /model /effort)."""
    t, handle, order = _fake_setup_send(monkeypatch, echo=True)
    r = t.send(handle, "/model sonnet", kind="setup")
    kinds = [k for k, _ in order]
    assert kinds == ["send", "settle", "echo"]        # settle BEFORE the echo test
    assert [x for k, x in order if k == "send"] == ["/model sonnet"]  # sent once, no resend
    assert r.get("verified") is True and not r.get("resent")


def test_setup_send_never_resends_when_echo_absent_after_settle(monkeypatch):
    """Card 2026-11-28 (audit rework #1): an engine line is typed ONCE. The old resend on a
    missing echo is gone — it typed the line twice (the double /model of 2026-07-07). Whether the
    line was taken is the delivery check's to say (NOT DELIVERED stops the step); the echo read
    after the settle is kept as ``verified``, for the record only."""
    t, handle, order = _fake_setup_send(monkeypatch, echo=False)
    r = t.send(handle, "/model sonnet", kind="setup")
    assert [x for k, x in order if k == "send"] == ["/model sonnet"]
    assert r.get("verified") is False and not r.get("resent")


def test_setup_send_sees_claude_fullscreen_echo_at_top_and_sends_once(monkeypatch):
    """claude's fullscreen TUI on the 300-row spawn grid: the setup echo lands at the TOP (row 12),
    the composer is pinned to the BOTTOM. The echo test must read the whole screen — the old
    60-row tail saw only blank rows + the composer and resent every line (2026-11-03, live)."""
    t = panes.LiveTransport()
    handle = panes.PaneHandle(role="CO", runtime="claude", session_id="s1", cwd="/x")
    sends: list = []
    monkeypatch.setattr(panes, "_send_line",
                        lambda sid, text, runtime="": sends.append(text) or {"ok": True})
    monkeypatch.setattr(t, "wait_ready", lambda h, **k: True)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    rows = [""] * 300
    rows[1] = " ▐▛███▛█   Claude Code v2.1.317"
    rows[12] = "❯ /model opus"
    rows[13] = "  ⎿  Set model to Opus 5.5 and saved as your default for new sessions"
    rows[296:300] = ["─" * 80, "❯", "─" * 80, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"]
    monkeypatch.setattr(panes.holo_terminal, "capture",
                        lambda sid, lines=None, **k: "\n".join(rows if lines is None else rows[-lines:]))
    r = t.send(handle, "/model opus", kind="setup")
    assert sends == ["/model opus"]                     # typed ONCE — no double /model
    assert r.get("verified") is True and not r.get("resent")


def test_non_setup_send_neither_settles_nor_echo_checks(monkeypatch):
    """A brief (non-setup) send is unchanged: no settle, no echo test, one send."""
    t, handle, order = _fake_setup_send(monkeypatch, echo=True)
    t.send(handle, "here is your briefing", kind="brief")
    assert [k for k, _ in order] == ["send"]           # just the one send


# --------------------------------------------- T4a.4 — train_runs anchors to MAIN checkout

def test_runs_root_anchors_to_main_checkout(tmp_path, monkeypatch):
    """A worktree-launched engine must write run artifacts to the MAIN suite root — the
    maiden run's logs died with a reaped crew worktree because SUITE_ROOT followed it."""
    main = tmp_path / "main"
    (main / ".git" / "worktrees" / "x").mkdir(parents=True)
    wt = main / ".crew-worktrees" / "x"
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {main}/.git/worktrees/x\n", encoding="utf-8")
    monkeypatch.delenv("OBSERVATORY_TRAIN_RUNS_DIR", raising=False)
    monkeypatch.setattr(config, "SUITE_ROOT", wt)          # engine "running from the worktree"
    assert runs._runs_root() == main / "train_runs"
    monkeypatch.setattr(config, "SUITE_ROOT", main)        # main checkout unchanged
    assert runs._runs_root() == main / "train_runs"


# ---------------------------------- brief-send landed-verify + retry (antigravity fix 2026-07-07)
def _count_keys(calls, key):
    return [c.get("key") for c in calls].count(key)


def test_send_line_types_once_and_submits_when_it_lands(monkeypatch):
    calls: list = []
    monkeypatch.setattr(panes.actions, "send_to_pane_by_id",
                        lambda sid, **kw: calls.append(kw) or {"ok": True})
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=10: "> here is your briefing")
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._send_line("s1", "here is your briefing")
    assert r == {"ok": True, "sent": True, "landed": True}
    assert _count_keys(calls, "ctrl-u") == 1        # body typed once
    assert _count_keys(calls, "enter") == 1         # submitted once


def test_send_line_types_once_even_when_swallowed(monkeypatch):
    # the antigravity swallow (zero echo on the first look). Card 2026-11-28 (audit rework #2):
    # the body is TYPED ONCE — the re-type wrote the same message up to three times when the
    # landed-check was blind — and ONE Enter; whether it was taken is the transport's delivery
    # check to say (NOT DELIVERED stops the step).
    calls: list = []
    monkeypatch.setattr(panes.actions, "send_to_pane_by_id",
                        lambda sid, **kw: calls.append(kw) or {"ok": True})
    seen = {"n": 0}
    def _cap(sid, lines=10):
        seen["n"] += 1
        return "" if seen["n"] == 1 else "> brief text here"   # swallowed once, then lands
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._send_line("s1", "brief text here")
    assert r["sent"] is True
    assert _count_keys(calls, "ctrl-u") == 1        # never retyped
    assert [c.get("text") for c in calls if c.get("text")] == ["brief text here"]
    assert _count_keys(calls, "enter") == 1         # one submit


# ---------------------------------- antigravity interactive menus (trust + /model picker) 2026-07-07
_AGY_PICKER = "\n".join([
    "> /model", "   Model set to Gemini 3.5 Flash (High)", "",
    "Switch Model", "",
    "  Gemini 3.5 Flash (Medium)",
    "> Gemini 3.5 Flash (High)      (current)",
    "  Claude Sonnet 4.6 (Thinking)",
    "  GPT-OSS 120B (Medium)", "",
    "Keyboard: ↑/↓ Navigate  enter Select  esc Go Back",
])


def test_agy_parse_picker_rows_and_cursor(monkeypatch):
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=30: _AGY_PICKER)
    opts = panes._agy_parse_picker("s")
    assert [n for n, _ in opts] == [
        "Gemini 3.5 Flash (Medium)", "Gemini 3.5 Flash (High)",
        "Claude Sonnet 4.6 (Thinking)", "GPT-OSS 120B (Medium)"]
    assert [i for i, (_n, c) in enumerate(opts) if c] == [1]   # cursor = current model


#: agy 1.5.20's answer to a typed ``/model <text>`` (live 2026-11-29): its own rows UNDER the box,
#: the lit one first, each with the model's id.
_AGY_ROWS = {
    "Gemini 3.8 Flash (Low)": "gemini-3.8-flash-low",
    "Gemini 3.8 Flash (Medium)": "gemini-3.8-flash-medium",
    "Gemini 4 Neon (High)": "gemini-4-neon-high",
    "Gemini 4 Neon (Low)": "gemini-4-neon-low",
    "Claude Opus 5.5 (High)": "claude-opus-5-5-high",
    "GPT-OSS 120B (Medium)": "gpt-oss-120b-medium",
}


def _agy_fake(monkeypatch):
    """A scripted agy pane: the box holds what was typed; under it, agy's rows that START with the
    typed name, the first one lit; an Enter on a lit row whose name IS the typed text runs it."""
    st = {"box": "", "said": [], "keys": []}

    def _send(sid, **kw):
        st["keys"].append(kw)
        if kw.get("key") == "ctrl-u":
            st["box"] = ""
        elif kw.get("text") is not None:
            st["box"] += kw["text"]
        elif kw.get("key") == "enter":
            arg = st["box"][len("/model "):]
            if st["box"].startswith("/model ") and arg in _AGY_ROWS:
                st["said"].append(f"  ⎿  Model set to {arg}")
                st["box"] = ""
        return {"ok": True}

    def _cap(sid, lines=None):
        rows = []
        if st["box"].startswith("/model "):
            arg = st["box"][len("/model "):].lower()
            hits = [(d, i) for d, i in _AGY_ROWS.items() if d.lower().startswith(arg)]
            rows = [(">" if k == 0 else " ") + f" {d:<28}{i}" for k, (d, i) in enumerate(hits)]
            rows += ["  ↑/↓ Navigate · enter Select · tab Complete"] if hits else []
        return "\n".join(["Antigravity CLI 1.5.20", *st["said"], "─" * 60, f"> {st['box']}",
                          "─" * 60, *rows])

    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    return st


#: the calibration's antigravity efforts (``agent_config.json`` ``efforts_by_model``)
_AGY_CAL = {"agents": {"antigravity": {"efforts_by_model": {
    "Gemini 3.8 Flash": ["low", "medium", "high"], "Gemini 4 Neon": ["low", "medium", "high",
                                                                      "xhigh"],
    "GPT-OSS 120B (Medium)": [], "Orchestrator": []}}}}


def _agy_cal(monkeypatch, cal=None):
    monkeypatch.setattr(panes.train_store, "read_agent_config", lambda: cal or _AGY_CAL)


def test_agy_model_is_one_command_and_one_enter(monkeypatch):
    """Owner, 2026-11-29: ``/model <model> (<Effort>)`` + Enter, then ``/effort`` separately — no
    menu, no arrow keys (the Orchestrator panel blocked every model below it)."""
    _agy_cal(monkeypatch)
    st = _agy_fake(monkeypatch)
    r = panes._agy_select_model("s", "Gemini 3.8 Flash", "low")
    assert r == {"ok": True, "moves": 0, "set": "Gemini 3.8 Flash (Low)"}
    keys = [k.get("key") or k.get("text") for k in st["keys"]]
    assert keys == ["ctrl-u", "/model Gemini 3.8 Flash (Low)", "enter"], keys


def test_agy_model_with_its_own_brackets_and_with_auto_effort(monkeypatch):
    _agy_cal(monkeypatch)
    st = _agy_fake(monkeypatch)
    assert panes._agy_select_model("s", "GPT-OSS 120B (Medium)", "low")["set"] == \
        "GPT-OSS 120B (Medium)"
    st["keys"].clear()
    r = panes._agy_select_model("s", "Gemini 4 Neon", "auto")    # auto: the model's high level
    assert r["ok"] and r["set"] == "Gemini 4 Neon (High)"
    assert [k.get("key") or k.get("text") for k in st["keys"]] == [
        "ctrl-u", "/model Gemini 4 Neon (High)", "enter"], "one typed line, never a probe"


@pytest.mark.parametrize("model, effort", [
    ("Gemini 3.8 Flash", "xhigh"),          # not offered for that model
    ("Orchestrator", None),                 # no effort level and no brackets: no row to name
    ("Orchestrator", "high"),               # …whatever the card's effort
    ("Gemini 4 Neon", "max"),               # not an agy effort
])
def test_agy_model_that_cannot_be_named_types_nothing(monkeypatch, model, effort):
    _agy_cal(monkeypatch)
    st = _agy_fake(monkeypatch)
    r = panes._agy_select_model("s", model, effort)
    assert r["ok"] is False and r["stage"] == "open", r
    assert st["keys"] == [], "nothing typed, nothing entered"


def test_agy_stale_calibration_clears_its_line_and_never_enters(monkeypatch):
    cal = {"agents": {"antigravity": {"efforts_by_model": {"Gemini 3.8 Flash": ["xhigh"]}}}}
    _agy_cal(monkeypatch, cal)
    st = _agy_fake(monkeypatch)
    r = panes._agy_select_model("s", "Gemini 3.8 Flash", "xhigh")   # agy lists no XHigh row
    assert r["ok"] is False and "does not light" in r["error"], r
    assert "enter" not in [k.get("key") for k in st["keys"]]
    assert st["keys"][-1].get("key") == "ctrl-u" and st["box"] == ""


def test_departure_passes_the_cards_effort_to_the_agy_model_line(monkeypatch):
    """Audit 2026-11-29: the generic setup loop sent agy's `/model` with no effort, so the step
    could never name its row."""
    calls = []

    class _T(panes.DryRunTransport):
        def send(self, handle, text, *, kind="brief", effort=None):
            calls.append((kind, text, effort))
            return {"ok": True, "sent": True}

    cfg = {"agents": {"antigravity": {"setup_template": ["/model {model}", "/effort {effort}"]}}}
    entry = {"agent": "antigravity", "model": "Gemini 3.8 Flash", "effort": "low"}
    t = _T()
    h = panes.PaneHandle(role="CO", runtime="antigravity", session_id="s1", cwd="/w")
    monkeypatch.setattr(t, "wait_ready", lambda *_a, **_k: True, raising=False)
    panes.spawn_and_brief_role("CO", {"slug": "x", "loadout": {"CO": entry}},
                               {"run_id": "", "workspace": "/w"}, t, cfg=cfg, handle=h,
                               briefing_for=lambda *_a: "BRIEF")
    setup = [c for c in calls if c[0] == "setup"]
    assert setup == [("setup", "/model Gemini 3.8 Flash", "low"), ("setup", "/effort low", None)]


def test_send_routes_antigravity_model_line_to_picker(monkeypatch):
    called = {}
    monkeypatch.setattr(panes, "_agy_select_model",
                        lambda sid, m, e=None: called.update(sid=sid, model=m, effort=e)
                        or {"ok": True})
    monkeypatch.setattr(panes, "_send_line",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not type /model inline")))
    t = panes.LiveTransport()
    h = panes.PaneHandle(role="CO", runtime="antigravity", session_id="s1", cwd="/x")
    r = t.send(h, "/model Gemini 3.8 Flash", kind="setup", effort="low")
    assert r["ok"] and r["sent"]
    assert called == {"sid": "s1", "model": "Gemini 3.8 Flash", "effort": "low"}


def test_wait_ready_confirms_trust_for_every_runtime(monkeypatch):
    # run 2026-07-11_0002: codex ALSO boots into a trust menu (numbered — the bootstrap's digits
    # selected 'No, exit' and the pane DIED), so the boot gate confirms trust for ALL runtimes.
    hits = []
    monkeypatch.setattr(panes, "_confirm_trust", lambda sid, **k: hits.append(sid) or True)

    class _PS:
        def update(self, sid, t): return "IDLE"
        def state_since(self, sid): return 0.0
    monkeypatch.setattr(panes.holo_terminal, "PaneState", lambda: _PS())
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    t = panes.LiveTransport()
    for i, rt in enumerate(("antigravity", "codex", "opencode", "claude")):
        t.wait_ready(panes.PaneHandle(role="CO", runtime=rt, session_id=f"s{i}", cwd="/x"), timeout=1.0)
    assert hits == ["s0", "s1", "s2", "s3"]


_CODEX_TRUST = "\n".join([
    "You are in /home/x/repo/.train-worktrees/2026-07-11_0002",
    "Note: You’re in a subdirectory of a Git project. Trusting will apply to the whole project.",
    "Do you trust the contents of this directory?", "",
    "› 1. Yes, continue",
    "  2. No, exit", "",
])


#: A pane that CLEARS its dialog once answered, which is what a real one does. The stubs here
#: used to return the same menu forever: harmless while `_confirm_trust` returned after one Enter,
#: and impossible once it verifies the dialog is GONE before reporting success. The key
#: assertions below are unchanged — they are what these tests are about.
#: Arrow keys MOVE the "› " cursor between the numbered rows, as a real menu does: since run
#: 2026-10-30_0004 `_confirm_trust` presses Enter only after it SEES the cursor on the affirmative.
def _answering_pane(menu, keys, monkeypatch, settled="  ? for shortcuts"):
    state = {"screen": menu}

    def _move(step):
        lines = state["screen"].split("\n")
        rows = [i for i, line in enumerate(lines) if line[2:3].isdigit()]
        cur = next(i for i in rows if lines[i].startswith("› "))
        to = rows[max(0, min(len(rows) - 1, rows.index(cur) + step))]
        lines[cur], lines[to] = "  " + lines[cur][2:], "› " + lines[to][2:]
        state["screen"] = "\n".join(lines)

    def _send(sid, **kw):
        keys.append(kw.get("key"))
        if kw.get("key") in ("up", "down"):
            _move(-1 if kw.get("key") == "up" else 1)
        if kw.get("key") == "enter":
            state["screen"] = settled
        return {"ok": True}

    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=16: state["screen"])
    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)


def test_confirm_trust_answers_codex_menu_affirmatively(monkeypatch):
    keys = []
    _answering_pane(_CODEX_TRUST, keys, monkeypatch)
    assert panes._confirm_trust("s") is True
    assert keys == ["enter"]                # cursor already on '1. Yes, continue' -> plain Enter


def test_confirm_trust_never_enters_on_the_decline_row(monkeypatch):
    screen = _CODEX_TRUST.replace("› 1. Yes, continue", "  1. Yes, continue").replace(
        "  2. No, exit", "› 2. No, exit")
    keys = []
    _answering_pane(screen, keys, monkeypatch)
    assert panes._confirm_trust("s") is True
    assert keys == ["up", "enter"]          # step OFF 'No, exit' first — a bare Enter would QUIT


# ---------------------------------- codex combined model+effort picker (probed live 2026-07-10)
# VERBATIM captures from a real codex-cli 0.144.1 pane (run 2026-07-10_0002) — the two picker
# stages the navigator must read. Kept as fixtures so the parser is proven against real screens.
_CODEX_MODEL_PICKER = "\n".join([
    "  Select Model and Effort",
    "  Access legacy models by running codex -m <model_name> or in your config.toml",
    "",
    "  1. gpt-5.6-sol (current)  Latest frontier agentic coding model.",
    "  2. gpt-5.6-terra          Balanced agentic coding model for everyday work.",
    "  3. gpt-5.6-luna           Fast and affordable agentic coding model.",
    "› 4. gpt-5.5                Frontier model for complex coding, research, and real-world work.",
    "  5. gpt-5.4                Strong model for everyday coding.",
    "  6. gpt-5.4-mini           Small, fast, and cost-efficient model for simpler coding tasks.",
    "",
    "  Press enter to confirm or esc to go back",
])
_CODEX_EFFORT_PICKER = "\n".join([
    "  Select Reasoning Level for gpt-5.6-sol",
    "",
    "› 1. Low (default)  Fast responses with lighter reasoning",
    "  2. Medium         Balances speed and reasoning depth for everyday tasks",
    "  3. High           Greater reasoning depth for complex problems",
    "  4. Extra high     Extra high reasoning depth for complex problems",
    "  5. Max            Maximum reasoning depth for the hardest problems",
    "  6. Ultra          Maximum reasoning with automatic task delegation",
    "",
    "  Press enter to confirm or esc to go back",
])


def test_codex_parse_model_picker_rows_and_cursor(monkeypatch):
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=40: _CODEX_MODEL_PICKER)
    opts = panes._codex_parse_picker("s", header="Select Model and Effort",
                                     row_of=panes._codex_row_slug)
    # slugs are exact tokens — gpt-5.4 and gpt-5.4-mini are distinct (no substring bleed)
    assert [v for v, _ in opts] == [
        "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini"]
    assert [i for i, (_v, c) in enumerate(opts) if c] == [3]     # cursor on row 4 (gpt-5.5)


def test_codex_parse_effort_picker_labels(monkeypatch):
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=40: _CODEX_EFFORT_PICKER)
    opts = panes._codex_parse_picker("s", header="Select Reasoning Level",
                                     row_of=panes._codex_row_effort)
    assert [v for v, _ in opts] == ["low", "medium", "high", "extra high", "max", "ultra"]
    assert [i for i, (_v, c) in enumerate(opts) if c] == [0]     # cursor on Low (default)


def test_codex_row_slug_exact_token_not_substring():
    # the gpt-5.4 / gpt-5.4-mini trap: the extractor must return the exact slug token
    assert panes._codex_row_slug("  5. gpt-5.4                Strong model.") == "gpt-5.4"
    assert panes._codex_row_slug("  6. gpt-5.4-mini           Small model.") == "gpt-5.4-mini"


def test_codex_row_slug_lower_cases_title_cased_rows():
    # codex 0.156 draws `GPT-6-Sol`; the calibrated slug (and a card's model) is `gpt-6-sol`
    assert panes._codex_row_slug("› 2. GPT-6-Sol              Workhorse model.") == "gpt-6-sol"
    assert panes._codex_row_slug("  1. GPT-6-Astra (default)  Frontier.") == "gpt-6-astra"


def test_codex_row_slug_display_name_with_space():
    # codex paints display names; ``GPT-6.1 Terra`` is slug ``gpt-6.1-terra`` (2026-11-11), not ``gpt-6.1``.
    assert panes._codex_row_slug("  3. GPT-6.1 Terra          GPT-6.1 Terra Codex model.") == "gpt-6.1-terra"
    assert panes._codex_row_slug("› 3. GPT-6.1 Terra (current)  GPT-6.1 Terra Codex model.") == "gpt-6.1-terra"


def test_codex_effort_label_map_covers_catalog():
    # every effort slug the config can seal must map to a real picker Label
    assert set(panes._CODEX_EFFORT_LABELS) == {"low", "medium", "high", "xhigh", "max", "ultra"}
    assert panes._CODEX_EFFORT_LABELS["xhigh"] == "Extra high"


def test_codex_select_model_navigates_both_stages(monkeypatch):
    # Drive the full two-stage flow with a scripted pane: pick gpt-5.5 then Extra high (xhigh).
    # stage "closed" models real codex: typing `/model` + Enter OPENS the picker (that first Enter
    # is the command submit, NOT a row select) — only Enters INSIDE the modal choose a row.
    models = ["gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "gpt-5.5", "gpt-5.4", "gpt-5.4-mini"]
    efforts = ["Low", "Medium", "High", "Extra high", "Max", "Ultra"]
    st = {"stage": "closed", "typed": "", "mcur": 0, "ecur": 0,
          "confirmed_model": None, "confirmed_effort": None}

    def _send(sid, **kw):
        k = kw.get("key")
        if "text" in kw:
            st["typed"] = kw["text"]; return {"ok": True}
        if st["stage"] == "closed":
            if k == "enter" and st["typed"] == "/model": st["stage"] = 1     # command opens picker
            return {"ok": True}
        if st["stage"] == 1:
            if k == "down": st["mcur"] = min(st["mcur"] + 1, len(models) - 1)
            elif k == "up": st["mcur"] = max(st["mcur"] - 1, 0)
            elif k == "enter":
                st["confirmed_model"] = models[st["mcur"]]; st["stage"] = 2   # effort stage opens
        elif st["stage"] == 2:
            if k == "down": st["ecur"] = min(st["ecur"] + 1, len(efforts) - 1)
            elif k == "up": st["ecur"] = max(st["ecur"] - 1, 0)
            elif k == "enter":
                st["confirmed_effort"] = efforts[st["ecur"]]; st["stage"] = 0
        return {"ok": True}

    def _cap(sid, lines=40):
        if st["stage"] == "closed":
            return "› " + st["typed"]
        if st["stage"] == 0:
            return f"• Model changed to {st['confirmed_model']} {st['confirmed_effort'].lower()}"
        if st["stage"] == 1:
            rows = ["  Select Model and Effort", ""] + [
                (">" if i == st["mcur"] else " ") + f" {i+1}. {m}  desc" for i, m in enumerate(models)]
            return "\n".join(rows + ["", "  Press enter to confirm or esc to go back"])
        rows = ["  Select Reasoning Level for X", ""] + [
            (">" if i == st["ecur"] else " ") + f" {i+1}. {e}  desc" for i, e in enumerate(efforts)]
        return "\n".join(rows + ["", "  Press enter to confirm or esc to go back"])

    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._codex_select_model("s", "gpt-5.5", "xhigh")
    assert r["ok"] is True
    assert st["confirmed_model"] == "gpt-5.5" and st["confirmed_effort"] == "Extra high"


def test_codex_select_model_unconfirmed_pick_is_a_confirm_miss_not_a_model_miss(monkeypatch):
    # Both stages are driven and Enter pressed, but the pane never shows 'Model changed to …' (the
    # toast scrolled off / the status bar drifted): the model was FOUND, so this must not look like
    # a picker miss — `stage: "confirm"` plus an error, never the bare ok=False the caller read as
    # "no match, needs calibration".
    models, efforts = ["gpt-6-sol", "gpt-6-luna"], ["Low", "Medium"]
    st = {"stage": "closed", "typed": "", "mcur": 0, "ecur": 0}

    def _send(sid, **kw):
        k = kw.get("key")
        if "text" in kw:
            st["typed"] = kw["text"]; return {"ok": True}
        if st["stage"] == "closed":
            if k == "enter" and st["typed"] == "/model": st["stage"] = 1
        elif st["stage"] == 1:
            if k == "down": st["mcur"] = min(st["mcur"] + 1, len(models) - 1)
            elif k == "enter": st["stage"] = 2
        elif st["stage"] == 2:
            if k == "down": st["ecur"] = min(st["ecur"] + 1, len(efforts) - 1)
            elif k == "enter": st["stage"] = 0
        return {"ok": True}

    def _cap(sid, lines=40):
        if st["stage"] in ("closed", 0):
            return "› ready"                                  # no toast, no status line
        opts, cur, head = ((models, st["mcur"], "Select Model and Effort") if st["stage"] == 1
                           else (efforts, st["ecur"], "Select Reasoning Level for X"))
        rows = [f"  {head}", ""] + [(">" if i == cur else " ") + f" {i+1}. {o}  desc"
                                     for i, o in enumerate(opts)]
        return "\n".join(rows + ["", "  Press enter to confirm or esc to go back"])

    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._codex_select_model("s", "gpt-6-luna", "low")
    assert r["ok"] is False and r["stage"] == "confirm" and "never confirmed" in r["error"]
    assert st["mcur"] == 1                                    # it really did land on the luna row


def _codex_noop_picker(monkeypatch, *, current_model, current_effort):
    """A codex picker that tags the rows it is ALREADY on ``(current)`` and, picking those same
    rows again, changes nothing — so no 'Model changed to …' toast and no status line ever render."""
    models, efforts = ["gpt-6-sol", "gpt-6-luna"], ["Low", "Medium"]
    st = {"stage": "closed", "typed": "", "mcur": 0, "ecur": 0}

    def _send(sid, **kw):
        k = kw.get("key")
        if "text" in kw:
            st["typed"] = kw["text"]; return {"ok": True}
        if st["stage"] == "closed":
            if k == "enter" and st["typed"] == "/model": st["stage"] = 1
        elif st["stage"] == 1:
            if k == "down": st["mcur"] = min(st["mcur"] + 1, len(models) - 1)
            elif k == "enter": st["stage"] = 2
        elif st["stage"] == 2:
            if k == "down": st["ecur"] = min(st["ecur"] + 1, len(efforts) - 1)
            elif k == "enter": st["stage"] = 0
        return {"ok": True}

    def _cap(sid, lines=40):
        if st["stage"] in ("closed", 0):
            return "› ready"
        opts, cur, head, mark = ((models, st["mcur"], "Select Model and Effort", current_model)
                                 if st["stage"] == 1 else
                                 (efforts, st["ecur"], "Select Reasoning Level for X", current_effort))
        rows = [f"  {head}", ""] + [(">" if i == cur else " ") + f" {i+1}. {o}"
                                     + (" (current)" if o == mark else "") + "  desc"
                                     for i, o in enumerate(opts)]
        return "\n".join(rows + ["", "  Press enter to confirm or esc to go back"])

    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)


def test_codex_select_model_noop_pick_of_the_current_rows_is_confirmed(monkeypatch):
    # run 2026-10-02_0007: codex saves every pick as its global default, so the AU opened ALREADY
    # on the coder's gpt-6-luna/low — re-picking it renders no toast, and the board screamed
    # "Model not found" while the AU ran on luna. Both rows tagged (current) = confirmed.
    _codex_noop_picker(monkeypatch, current_model="gpt-6-luna", current_effort="Low")
    r = panes._codex_select_model("s", "gpt-6-luna", "low")
    assert r["ok"] is True, r


def test_codex_select_model_noop_needs_both_rows_current(monkeypatch):
    # the model was current but the requested effort was NOT — a real change that never confirmed
    _codex_noop_picker(monkeypatch, current_model="gpt-6-luna", current_effort="Medium")
    r = panes._codex_select_model("s", "gpt-6-luna", "low")
    assert r["ok"] is False and r["stage"] == "confirm"


def test_codex_select_model_auto_effort_takes_model_default(monkeypatch):
    # effort auto/None -> a bare Enter on the effort stage's (default) row, never a wrong pick
    st = {"stage": "closed", "typed": "", "enter_on_effort_default": False}
    models = ["gpt-5.6-sol", "gpt-5.5"]

    def _send(sid, **kw):
        k = kw.get("key")
        if "text" in kw:
            st["typed"] = kw["text"]; return {"ok": True}
        if st["stage"] == "closed":
            if k == "enter" and st["typed"] == "/model": st["stage"] = 1     # command opens picker
        elif st["stage"] == 1 and k == "enter": st["stage"] = 2              # model chosen (cursor row1)
        elif st["stage"] == 2 and k == "enter":
            st["enter_on_effort_default"] = True; st["stage"] = 0            # default effort taken
        return {"ok": True}

    def _cap(sid, lines=40):
        if st["stage"] == "closed":
            return "› " + st["typed"]
        if st["stage"] == 0:
            return "• Model changed to gpt-5.6-sol low"
        if st["stage"] == 1:
            rows = ["  Select Model and Effort", ""] + [
                (">" if i == 0 else " ") + f" {i+1}. {m}  desc" for i, m in enumerate(models)]
            return "\n".join(rows + ["", "  Press enter to confirm or esc to go back"])
        return "\n".join(["  Select Reasoning Level for gpt-5.6-sol", "",
                          "› 1. Low (default)  x", "  2. Medium  y",
                          "  Press enter to confirm or esc to go back"])

    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._codex_select_model("s", "gpt-5.6-sol", "auto")
    assert r["ok"] is True and st["enter_on_effort_default"] is True


def test_codex_select_model_unknown_model_escapes_and_reports(monkeypatch):
    # a sealed model the picker no longer offers -> ESC (never Enter), reported for calibration
    keys = []
    def _send(sid, **kw): keys.append(kw); return {"ok": True}
    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=40: _CODEX_MODEL_PICKER)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._codex_select_model("s", "gpt-9-imaginary", "high")
    assert r["ok"] is False and r["stage"] == "model"
    assert keys[-1].get("key") == "escape"           # bailed cleanly, kept the CLI default


def test_send_routes_codex_model_line_to_picker(monkeypatch):
    called = {}
    monkeypatch.setattr(panes, "_codex_select_model",
                        lambda sid, m, e: called.update(sid=sid, model=m, effort=e) or {"ok": True})
    monkeypatch.setattr(panes, "_send_line",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not type /model inline")))
    t = panes.LiveTransport()
    h = panes.PaneHandle(role="AU", runtime="codex", session_id="s1", cwd="/x")
    r = t.send(h, "/model gpt-5.6-sol", kind="setup", effort="high")
    assert r["ok"] and r["sent"]
    assert called == {"sid": "s1", "model": "gpt-5.6-sol", "effort": "high"}


def test_codex_parse_picker_returns_empty_on_a_normal_reply(monkeypatch):
    # THE anti-transcript-leak guard: a plain codex chat reply is NOT a picker — parse -> [] so
    # the navigator never mistakes a genuine answer's words for selectable rows (esc/enter safe).
    reply = "\n".join([
        "› explain the repo",
        "",
        "• I looked at 3 files. 1. app.py wires routes. 2. train_store.py persists cards.",
        "  Model behaviour: the loadout picker is honest. Ready.",
        "",
        "› ",
    ])
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=40: reply)
    assert panes._codex_parse_picker("s", header="Select Model and Effort",
                                     row_of=panes._codex_row_slug) == []
    assert panes._codex_parse_picker("s", header="Select Reasoning Level",
                                     row_of=panes._codex_row_effort) == []


def test_codex_picker_plan_covers_all_axes():
    plan = panes.codex_picker_plan
    assert plan({"model": "auto", "effort": "auto"}) is None            # nothing to do
    assert plan({"model": "gpt-5.6-sol", "effort": "auto"}) == {"model": "gpt-5.6-sol", "effort": None}
    assert plan({"model": "auto", "effort": "high"}) == {"model": None, "effort": "high"}  # keep current
    assert plan({"model": "gpt-5.5", "effort": "xhigh"}) == {"model": "gpt-5.5", "effort": "xhigh"}
    assert plan({}) is None                                             # empty entry = auto/auto


def test_launch_sequence_line_codex_is_honest_about_effort():
    lsl = panes.launch_sequence_line
    # auto/auto -> no picker step, just the brief
    assert lsl("AU", {"agent": "codex", "model": "auto", "effort": "auto"}) == "AU · codex → brief"
    # concrete model + effort -> the combined picker step shows BOTH
    assert (lsl("AU", {"agent": "codex", "model": "gpt-5.6-sol", "effort": "xhigh"})
            == "AU · codex → /model gpt-5.6-sol · xhigh → brief")
    # default model but a chosen effort -> honest '(current)' + the effort (the gap the auditor found)
    assert (lsl("AU", {"agent": "codex", "model": "auto", "effort": "high"})
            == "AU · codex → /model (current) · high → brief")


def test_codex_select_model_keep_current_applies_effort_only(monkeypatch):
    # model auto/empty -> DO NOT navigate stage 1 (keep the current model); Enter to reach the
    # effort stage, then set the requested effort. This is the auditor's 'default model, chosen
    # effort' path — the departure must NOT silently drop the effort.
    st = {"stage": "closed", "typed": "", "ecur": 0, "moved_in_stage1": False,
          "confirmed_effort": None}
    efforts = ["Low", "Medium", "High", "Extra high"]

    def _send(sid, **kw):
        k = kw.get("key")
        if "text" in kw:
            st["typed"] = kw["text"]; return {"ok": True}
        if st["stage"] == "closed":
            if k == "enter" and st["typed"] == "/model": st["stage"] = 1
        elif st["stage"] == 1:
            if k in ("up", "down"): st["moved_in_stage1"] = True          # must NOT happen
            elif k == "enter": st["stage"] = 2                            # keep current model
        elif st["stage"] == 2:
            if k == "down": st["ecur"] = min(st["ecur"] + 1, len(efforts) - 1)
            elif k == "up": st["ecur"] = max(st["ecur"] - 1, 0)
            elif k == "enter":
                st["confirmed_effort"] = efforts[st["ecur"]]; st["stage"] = 0
        return {"ok": True}

    def _cap(sid, lines=40):
        if st["stage"] == "closed":
            return "› " + st["typed"]
        if st["stage"] == 0:
            return f"• Model changed to gpt-5.6-sol {st['confirmed_effort'].lower()}"
        if st["stage"] == 1:
            return "\n".join(["  Select Model and Effort", "",
                              "› 1. gpt-5.6-sol (current)  desc", "  2. gpt-5.5  desc",
                              "  Press enter to confirm or esc to go back"])
        rows = ["  Select Reasoning Level for gpt-5.6-sol", ""] + [
            (">" if i == st["ecur"] else " ") + f" {i+1}. {e}  desc" for i, e in enumerate(efforts)]
        return "\n".join(rows + ["", "  Press enter to confirm or esc to go back"])

    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", _send)
    monkeypatch.setattr(panes.holo_terminal, "capture", _cap)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)
    r = panes._codex_select_model("s", "auto", "high")          # keep model, set effort=high
    assert r["ok"] is True
    assert st["moved_in_stage1"] is False                       # never navigated the model list
    assert st["confirmed_effort"] == "High"


def test_spawn_and_brief_codex_auto_model_still_applies_effort(monkeypatch):
    # End-to-end at the orchestration level: an AU codex loadout with model=auto, effort=high must
    # STILL drive the picker (a `/model` setup send carrying effort=high) — not silently skipped.
    sends = []

    class _T:
        def spawn(self, *, role, runtime, cwd):
            return panes.PaneHandle(role=role, runtime=runtime, session_id="s", cwd=cwd)
        def wait_ready(self, h, **k): return True
        def send(self, h, text, *, kind="brief", effort=None):
            sends.append((kind, text, effort)); return {"ok": True, "sent": True}
        def read_tail(self, h, lines=40): return ""
        def close(self, h): return {"ok": True}

    cfg = {"agents": {"codex": {"setup_template": ["/model {model}"]}}}
    card = {"loadout": {"AU": {"agent": "codex", "model": "auto", "effort": "high"}}}
    run = {"run_id": "r", "workspace": "/w", "branch": "b"}
    panes.spawn_and_brief_role("AU", card, run, _T(), cfg=cfg, briefing_for=lambda *a: "brief")
    setup = [s for s in sends if s[0] == "setup"]
    assert setup == [("setup", "/model", "high")]              # picker opened, effort carried
    assert ("brief", "brief", None) in sends


def test_spawn_and_brief_codex_both_auto_sends_no_setup(monkeypatch):
    # model=auto AND effort=auto -> nothing to change, no picker, just the brief (CLI keeps defaults)
    sends = []

    class _T:
        def spawn(self, *, role, runtime, cwd):
            return panes.PaneHandle(role=role, runtime=runtime, session_id="s", cwd=cwd)
        def wait_ready(self, h, **k): return True
        def send(self, h, text, *, kind="brief", effort=None):
            sends.append((kind, text, effort)); return {"ok": True, "sent": True}
        def read_tail(self, h, lines=40): return ""
        def close(self, h): return {"ok": True}

    cfg = {"agents": {"codex": {"setup_template": ["/model {model}"]}}}
    card = {"loadout": {"AU": {"agent": "codex", "model": "auto", "effort": "auto"}}}
    run = {"run_id": "r", "workspace": "/w", "branch": "b"}
    panes.spawn_and_brief_role("AU", card, run, _T(), cfg=cfg, briefing_for=lambda *a: "brief")
    assert [s for s in sends if s[0] == "setup"] == []
    assert [s for s in sends if s[0] == "brief"] == [("brief", "brief", None)]


# ---------------------------------- antigravity /effort setup step (2026-11-18)
# Before this, agy's setup was `/model` alone and picking a model resets the slider to that model's
# default, so every agy departure ran on Medium whatever effort the card sealed.
_AGY_RULE = "─" * 60


def _agy_screen(history, draft, effort):
    return "\n".join([" Welcome to the Antigravity CLI.", *history, _AGY_RULE, "> " + draft,
                      _AGY_RULE, "? for shortcuts" + " " * 40 + f"auto · Gemini 4 Hydrogen · {effort}"])


class _FakeAgy:
    """A pane drawn the way antigravity 1.5.11 draws it: a typed line sits in the input box; on Enter
    it is filed as a bare ``> /effort`` and answered ``Effort set to <level>`` — or ``answers``
    "other" (another answer, box cleared) / False (the Enter eaten, the text left in the box)."""

    def __init__(self, effort="medium", answers=True):
        self.history, self.draft, self.effort, self.answers = [], "", effort, answers
        self.sent = []

    def send(self, sid, **kw):
        self.sent.append(kw)
        if kw.get("key") == "ctrl-u":
            self.draft = ""
        elif kw.get("text") is not None:
            self.draft += kw["text"]
        elif kw.get("key") == "enter" and self.answers == "other":
            self.history += ["> /effort", "  ⎿  Unknown effort level"]
            self.draft = ""
        elif kw.get("key") == "enter" and self.answers:
            level = self.draft.split()[-1]
            self.history += ["> /effort", f"  ⎿  Effort set to {level}"]
            self.effort, self.draft = level, ""
        return {"ok": True, "sent": True}

    def capture(self, sid, lines=None):
        return _agy_screen(self.history, self.draft, self.effort)


def _with_fake_agy(monkeypatch, fake):
    monkeypatch.setattr(panes.actions, "send_to_pane_by_id", fake.send)
    monkeypatch.setattr(panes.holo_terminal, "capture", fake.capture)
    monkeypatch.setattr(panes.time, "sleep", lambda *_a: None)


def test_agy_setup_sends_effort_after_model_from_the_committed_template():
    lines = panes.resolve_setup_lines(
        {"agent": "antigravity", "model": "Gemini 4 Hydrogen", "effort": "xhigh"})
    assert lines == ["/model Gemini 4 Hydrogen", "/effort xhigh"]   # model first: it resets effort
    assert panes.resolve_setup_lines(
        {"agent": "antigravity", "model": "Gemini 4 Argon", "effort": "auto"}) == [
        "/model Gemini 4 Argon"]                                     # auto effort: agy's own default
    assert panes.resolve_setup_lines(
        {"agent": "antigravity", "model": "auto", "effort": "high"}) == ["/effort high"]


def test_agy_set_effort_is_confirmed_by_agys_answer_and_typed_once(monkeypatch):
    fake = _FakeAgy(effort="medium")
    _with_fake_agy(monkeypatch, fake)
    r = panes._agy_set_effort("s", "high")
    assert r == {"ok": True, "effort": "high"}
    assert fake.effort == "high"
    assert [k.get("key") for k in fake.sent].count("enter") == 1    # never typed twice
    assert [k.get("text") for k in fake.sent if k.get("text")] == ["/effort high"]


def test_agy_set_effort_without_an_answer_fails_and_says_what_the_pane_keeps(monkeypatch):
    fake = _FakeAgy(effort="medium", answers="other")
    _with_fake_agy(monkeypatch, fake)
    r = panes._agy_set_effort("s", "xhigh")
    # stage "confirm": said in the run's log, never the "needs calibration" window (audit #2)
    assert r["ok"] is False and r["stage"] == "confirm"
    assert "never confirmed" in r["error"] and "effort medium" in r["error"]
    assert [k.get("key") for k in fake.sent].count("enter") == 1


def test_agy_set_effort_left_in_the_box_is_a_stall(monkeypatch):
    # the Enter eaten: `/effort high` still in the input box — a STALL quoting the screen, never ok
    fake = _FakeAgy(effort="medium", answers=False)
    _with_fake_agy(monkeypatch, fake)
    r = panes._agy_set_effort("s", "high")
    assert r["ok"] is False and r.get("stalled") is True
    assert [k.get("key") for k in fake.sent].count("enter") == 1


def test_agy_set_effort_does_not_count_an_old_answer_as_new(monkeypatch):
    # an earlier `Effort set to high` on screen while the pane now runs low: the new /effort high
    # must earn its OWN answer (or the status line), not borrow the old one
    fake = _FakeAgy(effort="low", answers="other")
    fake.history = ["> /effort", "  ⎿  Effort set to high", "> /effort", "  ⎿  Effort set to low"]
    _with_fake_agy(monkeypatch, fake)
    assert panes._agy_set_effort("s", "high")["ok"] is False


def test_send_routes_antigravity_effort_line_to_the_checked_step(monkeypatch):
    called = {}
    monkeypatch.setattr(panes, "_agy_set_effort",
                        lambda sid, e: called.update(sid=sid, effort=e) or {"ok": True, "effort": e})
    monkeypatch.setattr(panes, "_send_line",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("echo path must not run")))
    monkeypatch.setattr(panes.LiveTransport, "clear_popups", lambda self, h: None)
    t = panes.LiveTransport()
    h = panes.PaneHandle(role="CO", runtime="antigravity", session_id="s1", cwd="/x")
    r = t.send(h, "/effort high", kind="setup")
    assert r["ok"] and r["sent"]
    assert called == {"sid": "s1", "effort": "high"}


class _FakeAgyOneSignal(_FakeAgy):
    """agy that confirms through ONE channel only: ``answer`` (the history line, status unchanged)
    or ``status`` (the status line moves, no answer line)."""

    def __init__(self, effort, via):
        super().__init__(effort=effort, answers=False)
        self.via = via

    def send(self, sid, **kw):
        if kw.get("key") == "enter":
            self.sent.append(kw)
            level = self.draft.split()[-1]
            self.history += ["> /effort"] + ([f"  ⎿  Effort set to {level}"]
                                             if self.via == "answer" else [])
            if self.via == "status":
                self.effort = level
            self.draft = ""
            return {"ok": True, "sent": True}
        return super().send(sid, **kw)


@pytest.mark.parametrize("via", ["answer", "status"])
def test_agy_set_effort_confirms_on_either_signal_alone(monkeypatch, via):
    fake = _FakeAgyOneSignal("medium", via)
    _with_fake_agy(monkeypatch, fake)
    assert panes._agy_set_effort("s", "high")["ok"] is True


def test_agy_status_already_on_the_level_proves_nothing(monkeypatch):
    # the status line named `high` before the step: only agy's own answer may confirm it now
    fake = _FakeAgy(effort="high", answers="other")
    _with_fake_agy(monkeypatch, fake)
    assert panes._agy_set_effort("s", "high")["ok"] is False


def test_agy_status_line_is_only_the_last_line_and_an_effort_word():
    assert panes._agy_status_effort(_agy_screen([], "", "xhigh")) == "xhigh"
    typing = "\n".join(["─" * 60, "> /effort high", "─" * 60,
                         " " * 80 + "auto · Gemini 4 Hydrogen · high"])
    assert panes._agy_status_effort(typing) == "high"
    assert panes._agy_status_effort(" " * 80 + "Gemini 4 Hydrogen · high") == "high"  # no mode
    assert panes._agy_status_effort("\n".join([" " * 40 + "low · medium · high",
                                                "  ● [19:19:06] tests running"])) == ""
    assert panes._agy_status_effort(" " * 80 + "1 task(s) · /tasks") == ""


def test_agy_set_effort_reads_the_screen_before_typing_anything(monkeypatch):
    fake = _FakeAgy(effort="medium")
    _with_fake_agy(monkeypatch, fake)
    monkeypatch.setattr(panes.holo_terminal, "capture", lambda sid, lines=None: "")
    r = panes._agy_set_effort("s", "high")
    assert r["ok"] is False and r["sent"] is False and r["stage"] == "open"
    assert fake.sent == []


def test_agy_effort_typed_in_the_box_is_the_trains_own_and_no_menu():
    # live 2026-11-18: `/effort high` typed, not submitted — no completion menu under the box,
    # only the status line; the guard owns the text, so the Enter goes in (audit #1)
    from common import popups
    screen = (Path(__file__).parent / "fixtures" / "popups"
              / "antigravity_1.5.11_effort_typed.txt").read_text(encoding="utf-8")
    v = popups.detect(screen, "antigravity")
    assert v.state == "unknown" and v.draft == "/effort high"
    assert popups.owns_draft(v, ["/effort high"])


def test_an_agy_effort_miss_is_logged_not_a_calibration_window(monkeypatch, tmp_path):
    recorded, logged = [], []
    monkeypatch.setattr(panes.panel_error, "record", lambda **kw: recorded.append(kw))
    monkeypatch.setattr(panes._runs, "append_log", lambda *a, **k: logged.append(a))

    class _T(panes.DryRunTransport):
        def send(self, handle, text, *, kind="brief", effort=None):
            super().send(handle, text, kind=kind, effort=effort)
            if text.startswith("/effort"):
                return {"ok": False, "sent": True, "stage": "confirm", "error": "never confirmed"}
            return {"ok": True, "sent": True}

    t = _T()
    card = {"loadout": {"CO": {"agent": "antigravity", "model": "Gemini 4 Hydrogen",
                               "effort": "high"}}}
    run = {"run_id": "2026-11-18_0099", "workspace": str(tmp_path), "branch": "b", "lane": 2}
    panes.spawn_and_brief_role("CO", card, run, t, briefing_for=lambda *a: "brief")
    assert recorded == []
    assert any("/effort high" in str(a) for a in logged)
    assert [r["text"] for r in t.records if r["kind"] == "send"][-1] == "brief"   # it still briefs
