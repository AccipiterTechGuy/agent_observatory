"""Closed Sessions, PART 4 — the PROBE flag, the 1-day auto-delete and the probe chat GC.

Three layers, in the order they matter:

  1. the FINGERPRINT (`recorder/probe.py`) — a pure function, so every §1 bullet of the card is a
     table row here, and so is every REAL thing it must never reach. This is the safety boundary:
     everything it says True to is eventually deleted, so the negative cases carry the weight;
  2. the RECORDING side — the flag stamped at seal, the backfill computed on read, and the
     probe-purge inside the existing hourly retention phase (age purge first, size pass after);
  3. the CHAT side — probe chats collected through `chat_history.store.delete_chat` (part 2's
     door, siblings included), with the live-pane and agent-runtime refusals proved.

Every artifact lives under pytest's tmp_path via monkeypatched config dirs — never the real
pane_logs/. Timestamps are real-clock based, because the chat GC compares a file's MTIME against
the sweep's `now` and the two must share a clock.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest

from observatory import config
from recorder import probe
from recorder import store

ROOT = Path(__file__).resolve().parent.parent
DAY = 86400.0


# ============================================================ 1. the FINGERPRINT (pure)

REPO = "/home/user/agent_observatory_v1"

#: every §1 bullet of the card — (kind, label, cwd, is_probe)
PROBES = [
    # rule 1 — kind == "shell" at a throwaway cwd
    ("shell", "bash", "/tmp/pytest-of-user/pytest-2642/test_live_transport_bash_round0"),
    ("shell", "bash", REPO + "/sandbox"),
    ("shell", "bash", REPO + "/sandbox/"),                       # a trailing slash is the same cwd
    ("shell", "shell", REPO + "/.train-worktrees/2026-07-27_0002/sandbox"),
    ("shell", "bash", REPO + "/.crew-worktrees/crew_2026/agent_observatory"),
    # rule 2 — a probe LABEL at any cwd
    ("shell", "crew-test", REPO + "/.train-worktrees/2026-07-27_0001/sandbox"),
    ("shell", "td", REPO + "/.train-worktrees/2026-07-27_0001/agent_observatory"),
    ("shell", "tc", REPO),
    ("shell", "tc-sleep", "/home/user"),
    ("shell", "stopper", "/home/user"),
    ("shell", "closeme", "/home/user"),
    ("shell", "python", REPO + "/sandbox"),
    ("shell", "ha08-target", "/home/user"),
    ("shell", "crew-probe", "/home/user"),
    ("shell", "CREW-TEST", "/home/user"),                        # case-insensitive
    # rule 3 — an AGENT kind in a sandbox / tmp cwd (a spawn probe)
    ("claude", "claude", REPO + "/sandbox"),
    ("codex", "codex", REPO + "/sandbox"),
    ("codex", "codex", "/tmp/train-calibration-scratch"),
    ("wavefront", "wavefront", REPO + "/.train-worktrees/2026-07-27_0002/sandbox"),
]

#: the REAL panes the fingerprint must be unable to reach — the load-bearing half
NOT_PROBES = [
    # a worktree ROLE pane: agent kind, worktree root or a dir inside it
    ("claude", "claude", REPO + "/.train-worktrees/2026-07-27_0001"),
    ("codex", "codex", REPO + "/.train-worktrees/2026-07-26_0007"),
    ("claude", "claude", REPO + "/.train-worktrees/2026-07-27_0001/agent_observatory"),
    ("kimi", "kimi", REPO + "/.crew-worktrees/crew_2026_07/agent_observatory"),
    # a real agent session at a real cwd
    ("claude", "claude", REPO),
    ("codex", "codex", "/home/user/projects/thing"),
    ("opencode", "opencode", REPO + "/agent_observatory"),
    # a genuine shell at a real cwd
    ("shell", "bash", REPO),
    ("shell", "bash", "/home/user"),
    ("shell", "zsh", REPO + "/agent_observatory"),
    # an UNKNOWN kind is never a probe, wherever it sits (the when-in-doubt rule)
    ("", "bash", REPO + "/sandbox"),
    ("gemini", "gemini", REPO + "/sandbox"),
    # the worktree CONTAINER itself has no run below it
    ("shell", "bash", REPO + "/.train-worktrees"),
    # nothing at all
    ("", "", ""),
]


@pytest.mark.parametrize("kind,label,cwd", PROBES)
def test_the_fingerprint_matches_every_verified_probe_shape(kind, label, cwd):
    assert probe.is_probe(kind, label, cwd) is True


@pytest.mark.parametrize("kind,label,cwd", NOT_PROBES)
def test_the_fingerprint_cannot_reach_a_real_pane(kind, label, cwd):
    assert probe.is_probe(kind, label, cwd) is False


def test_is_probe_meta_reads_a_recorder_meta_and_survives_junk():
    assert probe.is_probe_meta({"kind": "shell", "label": "tc", "cwd": REPO}) is True
    assert probe.is_probe_meta({"kind": "claude", "label": "claude", "cwd": REPO}) is False
    assert probe.is_probe_meta({}) is False
    assert probe.is_probe_meta(None) is False


def test_probe_flag_prefers_the_stamped_field_and_backfills_when_absent():
    """The backfill rule in one place: a stamped field always wins (so a meta corrected by hand
    to `false` stays out of the purge); a meta with no field is computed from the fingerprint."""
    stamped_false = {"kind": "shell", "label": "tc", "cwd": REPO, "probe": False}
    stamped_true = {"kind": "claude", "label": "claude", "cwd": REPO, "probe": True}
    assert probe.probe_flag(stamped_false) is False    # ...even though the fingerprint says True
    assert probe.probe_flag(stamped_true) is True
    assert probe.probe_flag({"kind": "shell", "label": "tc", "cwd": REPO}) is True
    assert probe.probe_flag({"kind": "claude", "label": "claude", "cwd": REPO}) is False


def test_the_agent_kind_list_matches_the_front_end():
    """`recorder/probe.py` and `static/app.js` must agree on what an AGENT is: the page hides
    every non-agent row, the fingerprint's rule 3 fires only for an agent one. Two copies in two
    languages, pinned to each other so neither can drift into hiding (or deleting) a real kind."""
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    m = re.search(r"const AGENT_KINDS = \[(.*?)\];", js)
    assert m, "AGENT_KINDS not found in app.js"
    assert set(re.findall(r'"([^"]+)"', m.group(1))) == set(probe.AGENT_KINDS)


def test_is_shell_kind_is_the_pages_bucket_rule_not_the_fingerprints():
    """The LIST hides every non-agent kind; DELETION only ever considers the literal `shell`."""
    for kind in ("shell", "bash", "python", "", "gemini"):
        assert probe.is_shell_kind(kind) is True
    for kind in ("claude", "codex", "kimi", "WAVEFRONT"):
        assert probe.is_shell_kind(kind) is False


# ============================================================ 2. the RECORDING side

@pytest.fixture
def recdir(tmp_path, monkeypatch):
    """A fresh RECORDER_DIR (+ its chat/tool/code siblings) under tmp_path, clean RAM index."""
    d = tmp_path / "pane_logs"
    monkeypatch.setattr(config, "RECORDER_DIR", d)
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d / "chat_history")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", d / "tool_calls")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", d / "code_history")
    store._reset_state()
    yield d
    store._reset_state()


def _pane(sid, kind="claude", cwd="", label=None):
    return {"pane_id": sid, "agent_kind": kind, "command": kind,
            "session": label or kind, "cwd": cwd, "created_at": "2026-07-27T10:00:00"}


def _closed_meta(d, sid):
    p = d / "closed" / f"{sid}.meta.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def _seal(sid, kind, cwd, label, t0):
    """Run a pane through the recorder's real ingest -> two-sync seal debounce."""
    p = _pane(sid, kind=kind, cwd=cwd, label=label)
    store.sync([p], {sid: "line"}, now=t0)
    store.sync([], {}, now=t0 + 1.0)
    store.sync([], {}, now=t0 + 2.0)


def test_seal_stamps_the_probe_flag_both_ways(recdir):
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now)
    _seal("bbbbbbbbbbb2", "claude", "/home/x/repo", "claude", now)
    assert _closed_meta(recdir, "aaaaaaaaaaa1")["probe"] is True
    assert _closed_meta(recdir, "bbbbbbbbbbb2")["probe"] is False


def test_list_recordings_backfills_a_meta_that_has_no_field_without_rewriting_it(recdir):
    """No migration pass: an old meta keeps its exact bytes, the flag is derived on read."""
    store._ensure_dirs()
    old = recdir / "closed" / "ccccccccccc3.meta.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    raw = {"sid": "ccccccccccc3", "label": "crew-test", "kind": "shell",
           "cwd": "/home/x/repo", "closed_at": time.time()}
    old.write_text(json.dumps(raw), encoding="utf-8")
    before = old.read_bytes()
    rows = {r["sid"]: r for r in store.list_recordings()}
    assert rows["ccccccccccc3"]["probe"] is True
    assert old.read_bytes() == before          # read-only: the meta on disk is untouched
    assert "probe" not in json.loads(before)


def test_probe_purge_takes_a_day_old_probe_and_spares_a_fresh_one(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)     # the AGE purge must not fire
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 25 * 3600)   # 25h old probe
    _seal("bbbbbbbbbbb2", "shell", "/home/x/sandbox", "bash", now - 3600)        # 1h old probe
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert not (recdir / "closed" / "aaaaaaaaaaa1.meta.json").exists()
    assert not (recdir / "closed" / "aaaaaaaaaaa1.log").exists()
    assert (recdir / "closed" / "bbbbbbbbbbb2.meta.json").exists()


def test_probe_purge_never_takes_a_real_shell_or_a_role_pane(recdir, monkeypatch):
    """The sharp end: a NON-probe shell aged 30 days is left to the normal age purge (which is
    disabled here, so it must survive), and a worktree ROLE pane is untouched at any age."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    repo = "/home/user/agent_observatory_v1"
    _seal("ddddddddddd4", "shell", repo, "bash", now - 30 * DAY)              # genuine old shell
    _seal("eeeeeeeeeee5", "claude", repo + "/.train-worktrees/r1", "claude",  # role pane
          now - 400 * DAY)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert (recdir / "closed" / "ddddddddddd4.meta.json").exists()
    assert (recdir / "closed" / "eeeeeeeeeee5.meta.json").exists()


def test_the_probe_retain_window_is_configurable(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    monkeypatch.setattr(config, "RECORDER_PROBE_RETAIN_S", 30 * DAY)
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 25 * 3600)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert (recdir / "closed" / "aaaaaaaaaaa1.meta.json").exists()   # 25h < a 30-day window


def test_the_probe_purge_writes_the_existing_purged_registry_row(recdir, monkeypatch):
    """The registry stays APPEND-ONLY and reuses the existing event — no new row kind."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 25 * 3600)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    evs = [json.loads(l) for l in (recdir / "registry.jsonl").read_text(encoding="utf-8").splitlines()]
    purged = [e for e in evs if e["ev"] == "purged"]
    assert [e["sid"] for e in purged] == ["aaaaaaaaaaa1"]
    assert {e["ev"] for e in evs} <= {"seen", "sealed", "purged"}


def test_the_probe_purge_is_summarised_once_per_sweep(recdir, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 25 * 3600)
    store._last_retention = 0.0
    with caplog.at_level("INFO", logger=store.log.name):
        store.sync([], {}, now=now)
    lines = [r.getMessage() for r in caplog.records if "probe-purge" in r.getMessage()]
    assert len(lines) == 1 and "1 recordings" in lines[0]


def test_probe_purge_obeys_the_existing_hourly_gate(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 25 * 3600)
    store._last_retention = now - 60.0        # a sweep ran a minute ago
    store.sync([], {}, now=now)
    assert (recdir / "closed" / "aaaaaaaaaaa1.meta.json").exists()


def test_probe_purge_handles_a_collision_suffixed_recording(recdir, monkeypatch):
    """A re-used sid seals as `<sid>-2`; the purge must reuse `_delete_closed`'s naming."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 26 * 3600)
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 25 * 3600)
    assert (recdir / "closed" / "aaaaaaaaaaa1-2.meta.json").exists()
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert not (recdir / "closed" / "aaaaaaaaaaa1-2.meta.json").exists()
    assert not (recdir / "closed" / "aaaaaaaaaaa1-2.log").exists()


# ============================================================ 3. the CHAT side

def _chat_for(pane, text, runtime="shell"):
    """Mint a chat through the REAL writer, then return its chat_id."""
    from chat_history import store as chat_store
    pane = dict(pane, runtime=runtime)
    chat_store.append_user_message(pane, text, from_sendbox=True)
    return chat_store.lookup_chat_id(pane)


def _chat_pane(sid, cwd="/home/x/sandbox", pid=4242):
    return {"pane_id": sid, "pid": pid, "process_start_time": float(pid),
            "command": "bash", "cwd": cwd}


def _age(path: Path, seconds: float, now: float) -> None:
    import os
    os.utime(path, (now - seconds, now - seconds))


def _chat_file(chat_id):
    from chat_history import store as chat_store
    return chat_store._find_chat_file(chat_id)


def test_probe_chat_gc_takes_a_marker_chat_with_its_siblings(recdir, monkeypatch):
    """The prober's MARK_* pair: runtime=shell + a marker + 25h old + no live pane."""
    from tool_calls import store as tool_store
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    pane = _chat_pane("aaaaaaaaaaa1")
    cid = _chat_for(pane, "echo MARK_BASH_7a1")
    tool_store.append_tool_call(pane, {"tool": "Bash", "target": "echo MARK_BASH_7a1",
                                       "status": "ok"})
    sibling = Path(config.TOOL_CALLS_DIR) / f"{cid}.jsonl"
    assert _chat_file(cid) is not None and sibling.is_file()
    _age(_chat_file(cid), 25 * 3600, now)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert _chat_file(cid) is None
    assert not sibling.exists()          # delete_chat's own sibling sweep did this, not us


def test_probe_chat_gc_spares_a_fresh_chat_a_live_pane_and_an_agent(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    fresh = _chat_pane("aaaaaaaaaaa1")
    live = _chat_pane("bbbbbbbbbbb2", pid=4243)
    agent = _chat_pane("ccccccccccc3", pid=4244)
    fresh_id = _chat_for(fresh, "echo MARK_BASH_7a1")
    live_id = _chat_for(live, "echo MARK_BASH_7a1")
    agent_id = _chat_for(agent, "echo MARK_BASH_7a1", runtime="claude")
    for cid in (fresh_id, live_id, agent_id):
        _age(_chat_file(cid), 25 * 3600, now)
    _age(_chat_file(fresh_id), 60.0, now)          # …except this one, which is an hour old
    store._last_retention = 0.0
    store.sync([_pane("bbbbbbbbbbb2", kind="shell")], {"bbbbbbbbbbb2": "x"}, now=now)
    assert _chat_file(fresh_id) is not None, "a chat inside the window must be kept"
    assert _chat_file(live_id) is not None, "a LIVE pane's chat must never be collected"
    assert _chat_file(agent_id) is not None, "an agent chat must never be collected"


def test_probe_chat_gc_takes_a_chat_whose_recording_is_probe_flagged(recdir, monkeypatch):
    """No marker in the text at all — the evidence is the pane's PROBE-flagged recording."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    pane = _chat_pane("aaaaaaaaaaa1")
    cid = _chat_for(pane, "just some shell output")
    _age(_chat_file(cid), 25 * 3600, now)
    _seal("aaaaaaaaaaa1", "shell", "/home/x/sandbox", "bash", now - 26 * 3600)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert _chat_file(cid) is None


def test_probe_chat_gc_spares_a_shell_whose_recording_says_it_is_real(recdir, monkeypatch):
    """A genuine shell at a real cwd: no marker, a NON-probe recording -> nothing to go on."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    pane = _chat_pane("aaaaaaaaaaa1", cwd="/home/user/agent_observatory_v1")
    cid = _chat_for(pane, "ls -la && make")
    _age(_chat_file(cid), 30 * DAY, now)
    _seal("aaaaaaaaaaa1", "shell", "/home/user/agent_observatory_v1", "bash", now - 31 * DAY)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert _chat_file(cid) is not None


def test_probe_chat_gc_spares_a_pane_whose_recording_is_still_open(recdir, monkeypatch):
    """An OPEN recording means the recorder has not sealed the pane — never touch its chat,
    even when the fingerprint would call it a probe."""
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    pane = _chat_pane("aaaaaaaaaaa1")
    cid = _chat_for(pane, "echo MARK_BASH_7a1")
    _age(_chat_file(cid), 25 * 3600, now)
    store.sync([_pane("aaaaaaaaaaa1", kind="shell", cwd="/home/x/sandbox")],
               {"aaaaaaaaaaa1": "x"}, now=now - 10.0)     # leaves an OPEN recording behind
    store._last_retention = 0.0
    store._retention_phase(now, set())                    # …and it is NOT in the live set
    assert _chat_file(cid) is not None


def test_probe_chat_gc_is_counted_in_the_one_summary_line(recdir, monkeypatch, caplog):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    cid = _chat_for(_chat_pane("aaaaaaaaaaa1"), "echo MARK_PY_9c3")
    _age(_chat_file(cid), 25 * 3600, now)
    store._last_retention = 0.0
    with caplog.at_level("INFO", logger=store.log.name):
        store.sync([], {}, now=now)
    lines = [r.getMessage() for r in caplog.records if "probe-purge" in r.getMessage()]
    assert len(lines) == 1 and "1 chats" in lines[0]


def test_probe_chat_gc_ignores_the_compacted_sidecar_as_a_candidate(recdir, monkeypatch):
    """A `_compacted` sidecar is not a chat of its own — it must never be picked up directly
    (delete_chat takes it with its parent), and an AGENT's sidecar must survive untouched."""
    from chat_history import store as chat_store
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    agent = _chat_pane("ccccccccccc3", pid=4245)
    agent_id = _chat_for(agent, "a real conversation", runtime="claude")
    assert chat_store.write_compacted_file(agent_id, "THE BRIEFING")["ok"]
    sidecar = chat_store._find_compacted_file(agent_id)
    _age(sidecar, 30 * DAY, now)
    _age(_chat_file(agent_id), 30 * DAY, now)
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert chat_store._find_compacted_file(agent_id) is not None
    assert _chat_file(agent_id) is not None


def test_the_gc_never_reimplements_deletion(recdir, monkeypatch):
    """Composition, proved at the seam: with `delete_chat` stubbed out, the probe chat's file is
    still on disk afterwards — this module decides WHICH chat, never HOW to remove one."""
    from chat_history import store as chat_store
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)
    now = time.time()
    cid = _chat_for(_chat_pane("aaaaaaaaaaa1"), "echo MARK_BASH_7a1")
    _age(_chat_file(cid), 25 * 3600, now)
    calls = []
    monkeypatch.setattr(chat_store, "delete_chat",
                        lambda chat_id: calls.append(chat_id) or {"ok": True, "deleted": False})
    store._last_retention = 0.0
    store.sync([], {}, now=now)
    assert calls == [cid]
    assert _chat_file(cid) is not None
