"""test_recorder.py — recorder/store.py unit + scenario tests (SPEC_PANE_RECORDER §14).

All filesystem artifacts live under pytest's tmp_path via a monkeypatched config.RECORDER_DIR
— never the real pane_logs/ dir. The module-level RAM singleton is reset per test.

Covers: delta-append / repaint-dedup; cold-registration meta (+crew_id inference, arena None);
warm-restart no-backfill + marker; frame-tail slice; first-frame cap; 64MB cap + marker;
absent_count debounce (1 blip != seal, 2 -> seal); reader retry across in-flight seal;
retention age + size; registry rows + rotation; atomic meta on injected failure; disabled no-op.
"""
from __future__ import annotations

import json
import logging

import pytest

from observatory import config
from recorder import store


@pytest.fixture
def recdir(tmp_path, monkeypatch):
    """A fresh RECORDER_DIR under tmp_path + a clean RAM index, RECORDER_ENABLED on."""
    d = tmp_path / "pane_logs"
    monkeypatch.setattr(config, "RECORDER_DIR", d)
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    store._reset_state()
    yield d
    store._reset_state()


def _pane(sid="S1", kind="claude", cwd="", created="2026-06-12T10:00:00", label=None):
    return {"pane_id": sid, "agent_kind": kind, "command": kind,
            "session": label or f"{kind}-pane", "cwd": cwd, "created_at": created}


def _read_log(d, sid, closed=False):
    p = d / ("closed" if closed else "open") / f"{sid}.log"
    return p.read_text(encoding="utf-8") if p.exists() else None


def _read_meta(d, sid, closed=False):
    p = d / ("closed" if closed else "open") / f"{sid}.meta.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


# ---- delta-append / repaint dedup ------------------------------------------

def test_delta_append_no_repaint_dup(recdir):
    p = _pane("S1")
    store.sync([p], {"S1": "line a\nline b\nline c"}, now=1.0)
    store.sync([p], {"S1": "line b\nline c\nline d"}, now=2.0)   # scroll: one new line
    store.sync([p], {"S1": "line b\nline c\nline d"}, now=3.0)   # identical repaint -> nothing
    assert _read_log(recdir, "S1").splitlines() == ["line a", "line b", "line c", "line d"]


def test_wholesale_repaint_records_full_frame(recdir):
    """A no-overlap repaint (alt-screen TUI) records the whole new frame (§1 honesty note)."""
    p = _pane("S1")
    store.sync([p], {"S1": "screen one\nfoo"}, now=1.0)
    store.sync([p], {"S1": "totally\ndifferent\nscreen"}, now=2.0)
    lines = _read_log(recdir, "S1").splitlines()
    assert lines == ["screen one", "foo", "totally", "different", "screen"]


def test_trailing_newline_frames_do_not_duplicate(recdir):
    """Frames ending with newline / blank padding rows must NOT re-append wholesale.

    A trailing '' element (cap.split('\\n') on a newline-terminated render, or pyte's
    blank bottom rows) breaks _delta's suffix/prefix overlap — prev ends with '',
    cur starts with content — so the WHOLE frame re-appended every pass. Caught by
    main-agent semantic validation 2026-06-12; _frame_tail now strips trailing blanks."""
    p = _pane("S1")
    store.sync([p], {"S1": "❯ user\nhello there\n"}, now=1.0)
    store.sync([p], {"S1": "❯ user\nhello there\n"}, now=2.0)                # repaint
    store.sync([p], {"S1": "❯ user\nhello there\n● assistant\nreply one\n\n\n"}, now=3.0)
    log = _read_log(recdir, "S1")
    assert log.count("hello there") == 1, "trailing-newline frame duplicated"
    assert log.splitlines() == ["❯ user", "hello there", "● assistant", "reply one"]


# ---- cold registration meta ------------------------------------------------

def test_cold_registration_meta_fields(recdir):
    store.sync([_pane("S1", kind="codex", cwd="/x/y", label="my-pane")],
               {"S1": "hi"}, now=42.0)
    meta = _read_meta(recdir, "S1")
    assert meta["sid"] == "S1" and meta["kind"] == "codex" and meta["label"] == "my-pane"
    assert meta["cwd"] == "/x/y" and meta["started_at"] == "2026-06-12T10:00:00"
    assert meta["first_seen"] == 42.0 and meta["truncated"] is False
    assert "absent_count" not in meta   # F-B: RAM-only, NEVER persisted
    assert "closed_at" not in meta


def test_crew_id_inferred_from_worktree_cwd(recdir):
    cwd = f"/repo/{config.CREW_WORKTREE_SUBDIR}/2026-06-12_0007/pkg"
    store.sync([_pane("S1", cwd=cwd)], {"S1": "x"}, now=1.0)
    assert _read_meta(recdir, "S1")["crew_id"] == "2026-06-12_0007"


def test_crew_id_none_for_arena_pane(recdir):
    """A jailed local soldier's arena cwd has no worktree segment -> crew_id None (S10)."""
    store.sync([_pane("S1", cwd="/some/arena/box/workspace")], {"S1": "x"}, now=1.0)
    assert _read_meta(recdir, "S1")["crew_id"] is None


# ---- warm restart ----------------------------------------------------------

def test_warm_restart_no_backfill_plus_marker(recdir):
    p = _pane("S1")
    store.sync([p], {"S1": "old line 1\nold line 2"}, now=1.0)
    before = _read_log(recdir, "S1")
    # simulate an obs restart: drop the RAM index, keep the on-disk open log.
    store._reset_state()
    store.sync([p], {"S1": "old line 1\nold line 2\nNEW after restart"}, now=2.0)
    after = _read_log(recdir, "S1").splitlines()
    # the marker is appended; the pre-restart content is preserved; NO backfill of the
    # window we missed (prev_frame seeded from the current tail -> only genuinely-new lines
    # appended AFTER the marker, here none because the frame matched the seed).
    assert store._RESTART_MARKER in after
    assert after[: len(before.splitlines())] == before.splitlines()
    # a further genuinely-new line after restart IS appended (delta works post-resume).
    store.sync([p], {"S1": "old line 1\nold line 2\nNEW after restart\nyet another"}, now=3.0)
    assert _read_log(recdir, "S1").splitlines()[-1] == "yet another"


# ---- frame-tail slice + first-frame cap ------------------------------------

def test_frame_tail_slice(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 3)
    monkeypatch.setattr(config, "RECORDER_FIRST_FRAME_MAX_LINES", 100)
    cap = "\n".join(f"L{i}" for i in range(10))   # 10 lines, tail bounds to last 3
    store.sync([_pane("S1")], {"S1": cap}, now=1.0)
    assert _read_log(recdir, "S1").splitlines() == ["L7", "L8", "L9"]


def test_first_frame_backfill_cap(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 10000)
    monkeypatch.setattr(config, "RECORDER_FIRST_FRAME_MAX_LINES", 3)
    cap = "\n".join(f"L{i}" for i in range(20))   # first frame capped to last 3 lines
    store.sync([_pane("S1")], {"S1": cap}, now=1.0)
    assert _read_log(recdir, "S1").splitlines() == ["L17", "L18", "L19"]


# ---- 64MB cap + truncation marker ------------------------------------------

def test_open_log_rolling_tail(recdir, monkeypatch):
    """open/<sid>.log is a bounded rolling buffer: it stays small and holds the MOST RECENT lines
    (no hard-truncate-and-stop). The full record lives in chat_history + the sealed closed/ tail."""
    monkeypatch.setattr(config, "RECORDER_OPEN_TAIL_BYTES", 400)   # tiny tail to trip fast
    monkeypatch.setattr(config, "RECORDER_OPEN_TAIL_LINES", 5)
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 100000)
    p = _pane("S1")
    for i in range(60):                                # each frame scrolls in one new line
        cap = "\n".join(f"output line {j}" for j in range(i + 1))
        store.sync([p], {"S1": cap}, now=float(i))
    log = _read_log(recdir, "S1")
    assert len(log.encode("utf-8")) <= 500             # stays bounded forever
    assert "output line 59" in log                     # newest kept
    assert "output line 0" not in log                  # oldest rolled off
    assert "truncated" not in log.lower()              # no hard-stop marker


def test_open_log_single_oversized_line_hard_capped(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_OPEN_TAIL_BYTES", 48)
    monkeypatch.setattr(config, "RECORDER_OPEN_TAIL_LINES", 5)
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 100000)
    monkeypatch.setattr(config, "RECORDER_FIRST_FRAME_MAX_LINES", 100)
    huge = "old-prefix-" + ("é" * 80) + "-newest-suffix"

    store.sync([_pane("S1")], {"S1": huge}, now=1.0)

    path = recdir / "open" / "S1.log"
    assert path.stat().st_size <= config.RECORDER_OPEN_TAIL_BYTES
    log = path.read_text(encoding="utf-8")
    assert "newest-suffix" in log
    assert "old-prefix" not in log


def test_open_log_denoised(recdir, monkeypatch):
    """The open log drops CR, braille spinner frames, and ANSI query-response remnants; real
    content (errors/output) is kept verbatim — that is what the Cli_loop_Engine reads."""
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 100000)
    p = _pane("S2")
    cap = "real content line\r\n⣻\n[?1;2c11;rgb:0b0b/0e0e/1414\n✕ [API Error: 403 exhausted]\nmore"
    store.sync([p], {"S2": cap}, now=1.0)
    log = _read_log(recdir, "S2")
    assert "real content line" in log and "more" in log
    assert "API Error: 403 exhausted" in log           # the error the engine needs is kept
    assert "\r" not in log and "⣻" not in log
    assert "[?1;2c" not in log and "rgb:" not in log


# ---- absent_count debounce (N3) --------------------------------------------

def test_absent_one_blip_not_sealed(recdir):
    p = _pane("S1")
    store.sync([p], {"S1": "x"}, now=1.0)
    store.sync([], {}, now=2.0)   # one absent sync — a momentary /sessions blip
    assert _read_log(recdir, "S1") is not None         # still open
    assert _read_log(recdir, "S1", closed=True) is None
    # pane comes back -> absent_count resets, never seals
    store.sync([p], {"S1": "x\ny"}, now=3.0)
    store.sync([], {}, now=4.0)
    assert _read_log(recdir, "S1") is not None         # one blip again, still open


def test_absent_two_consecutive_seals(recdir):
    p = _pane("S1")
    store.sync([p], {"S1": "x"}, now=1.0)
    store.sync([], {}, now=2.0)
    store.sync([], {}, now=3.0)   # second consecutive absent -> seal
    assert _read_log(recdir, "S1") is None
    assert _read_log(recdir, "S1", closed=True) == "x\n"
    meta = _read_meta(recdir, "S1", closed=True)
    assert meta["closed_at"] == 3.0 and meta["state"] == "crashed"


def test_disappeared_pane_reports_crash_tail_pointer_and_exactly_one_warning(recdir, caplog):
    pane = _pane("CRASH1", kind="kimi")
    pane["pid"] = 4321
    trace = "Kimi boot\nError: EMFILE: too many open files, watch '/srv/example/repo'\nNode.js v22"
    store.sync([pane], {"CRASH1": trace}, now=1.0)

    with caplog.at_level(logging.WARNING, logger="recorder.store"):
        store.sync([], {}, now=2.0)   # first trusted absence: debounce only
        store.sync([], {}, now=3.0)   # second trusted absence: crash-seal
        store.sync([], {}, now=4.0)   # no duplicate transition/warning

    rows = store.list_recordings()
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "crashed" and row["open"] is False
    assert row["exit_context"] == {
        "reason": "session_missing_between_polls", "exit_code": None, "pid": 4321,
    }
    assert row["recorder_tail_pointer"] == "closed/CRASH1.log"
    assert "EMFILE" in "\n".join(row["crash_tail"])
    warnings = [m for m in caplog.messages if "PANE CRASHED session CRASH1" in m]
    assert len(warnings) == 1


def test_explicit_close_remains_closed_not_crashed(recdir, caplog):
    pane = _pane("CLEAN1", kind="kimi")
    store.sync([pane], {"CLEAN1": "normal output"}, now=1.0)
    with caplog.at_level(logging.WARNING, logger="recorder.store"):
        assert store.mark_close_requested("CLEAN1", pane, now=2.0)
        assert store.finalize_explicit_close("CLEAN1", pane, now=2.1)

    row = store.list_recordings()[0]
    assert row["state"] == "closed" and row["open"] is False
    assert "crash_tail" not in row and "exit_context" not in row
    assert not [m for m in caplog.messages if "PANE CRASHED" in m]


def test_owner_close_seals_closed_not_crashed(recdir, caplog):
    """Operator report 2026-11-04: the Closed page showed almost every row as CRASHED — 174 of the
    185 were panes the train engine had deliberately closed itself."""
    store.sync([_pane("OWNED1")], {"OWNED1": "normal output"}, now=1.0)
    with caplog.at_level(logging.WARNING, logger="recorder.store"):
        assert store.finalize_owner_close("OWNED1", now=2.0)
        store.sync([], {}, now=3.0)
        store.sync([], {}, now=4.0)

    assert [row["state"] for row in store.list_recordings()] == ["closed"]
    assert not [m for m in caplog.messages if "PANE CRASHED" in m]


def test_owner_close_makes_no_row_for_a_pane_never_recorded(recdir):
    """A scratch pane killed before any poll saw it stays absent, not an empty closed row."""
    assert store.finalize_owner_close("NEVERSEEN", now=1.0) is False
    assert store.list_recordings() == []


def test_owner_close_from_another_process_leaves_one_row(recdir, caplog):
    """An engine run from the shell seals the files while the poller's RAM index still holds the
    pane: the poller must not add a second, false ``crashed`` row."""
    store.sync([_pane("OWNED2")], {"OWNED2": "normal output"}, now=1.0)
    poller_entry = store._open_index["OWNED2"]
    assert store.finalize_owner_close("OWNED2", now=2.0)
    store._open_index["OWNED2"] = poller_entry    # the poller's process never saw that seal
    store._finalized_ids.pop("OWNED2", None)
    with caplog.at_level(logging.WARNING, logger="recorder.store"):
        store.sync([], {}, now=3.0)
        store.sync([], {}, now=4.0)

    assert [row["state"] for row in store.list_recordings()] == ["closed"]
    assert "OWNED2" not in store._open_index
    assert not [m for m in caplog.messages if "PANE CRASHED" in m]


def test_a_pane_that_vanishes_with_no_owner_close_still_reads_crashed(recdir):
    """The real signal stays: nobody claimed this close, so it is still surfaced."""
    store.sync([_pane("LOST1")], {"LOST1": "normal output"}, now=1.0)
    store.sync([], {}, now=2.0)
    store.sync([], {}, now=3.0)
    assert [row["state"] for row in store.list_recordings()] == ["crashed"]


class _Rows(list):
    """list_panes_rich()'s shape: ptyd's requested closes ride along as an attribute."""

    def __init__(self, rows=(), closed_on_request=None):
        super().__init__(rows)
        self.enumeration_ok = True
        self.closed_on_request = dict(closed_on_request or {})


def test_a_pane_ptyd_was_asked_to_close_seals_closed_not_crashed(recdir, caplog):
    """Operator report 2026-11-15: all twelve panes of a Gamecraft Foundry run read CRASHED. Its
    auto-closer ends panes through ptyd's DELETE (it imports nothing of the observatory), so the
    pane simply vanished. ptyd now lists the ids it was asked to close; that is enough."""
    store.sync(_Rows([_pane("FOUNDRY1")]), {"FOUNDRY1": "the overseer approved"}, now=1.0)
    with caplog.at_level(logging.WARNING, logger="recorder.store"):
        store.sync(_Rows([], {"FOUNDRY1": 1.5}), {}, now=2.0)   # positive: no debounce needed
        store.sync(_Rows([], {"FOUNDRY1": 1.5}), {}, now=3.0)   # and no second transition

    rows = store.list_recordings()
    assert [row["state"] for row in rows] == ["closed"]
    meta = _read_meta(recdir, "FOUNDRY1", closed=True)
    assert meta["closed_at"] == 2.0
    assert meta["close_requested_at"] == 1.5 and meta["close_via"] == "ptyd"
    assert "exit_context" not in meta and "crash_tail" not in meta
    assert not [m for m in caplog.messages if "PANE CRASHED" in m]


def test_a_retained_dead_row_with_a_close_request_seals_closed(recdir):
    """A plain DELETE (SIGTERM) leaves an ``alive:false`` row for 30 s carrying the request."""
    store.sync(_Rows([_pane("TERM1")]), {"TERM1": "x"}, now=1.0)
    dead = dict(_pane("TERM1"), dead=True, exit_code=-15, close_requested_at=1.4)
    store.sync(_Rows([dead]), {}, now=2.0)
    store.sync(_Rows([dead]), {}, now=3.0)          # the retained row again: still one row
    assert [row["state"] for row in store.list_recordings()] == ["closed"]


def test_a_dead_row_nobody_asked_to_close_still_reads_crashed(recdir):
    store.sync(_Rows([_pane("DIED1")]), {"DIED1": "x"}, now=1.0)
    dead = dict(_pane("DIED1"), dead=True, exit_code=1, close_requested_at=None)
    store.sync(_Rows([dead], {"OTHER": 1.0}), {}, now=2.0)
    row = store.list_recordings()[0]
    assert row["state"] == "crashed"
    assert row["exit_context"]["reason"] == "process_exited_without_close_request"


def test_another_panes_close_request_does_not_relabel_a_crash(recdir):
    store.sync(_Rows([_pane("LOST2")]), {"LOST2": "x"}, now=1.0)
    store.sync(_Rows([], {"SOMEONE_ELSE": 1.0}), {}, now=2.0)
    store.sync(_Rows([], {"SOMEONE_ELSE": 1.0}), {}, now=3.0)
    assert [row["state"] for row in store.list_recordings()] == ["crashed"]


def test_a_ptyd_close_after_an_owner_close_elsewhere_leaves_one_row(recdir):
    """The train engine seals from its own process AND its DELETE lands in ptyd's list."""
    store.sync(_Rows([_pane("OWNED3")]), {"OWNED3": "x"}, now=1.0)
    poller_entry = store._open_index["OWNED3"]
    assert store.finalize_owner_close("OWNED3", now=2.0)
    store._open_index["OWNED3"] = poller_entry
    store._finalized_ids.pop("OWNED3", None)
    store.sync(_Rows([], {"OWNED3": 1.9}), {}, now=3.0)
    assert [row["state"] for row in store.list_recordings()] == ["closed"]
    assert _read_meta(recdir, "OWNED3-2", closed=True) is None


def test_a_closed_pane_seen_after_an_observatory_restart_is_not_reopened(recdir):
    """A retained dead row polled by a freshly restarted observatory (empty RAM) is skipped."""
    store.sync(_Rows([_pane("TERM2")]), {"TERM2": "x"}, now=1.0)
    dead = dict(_pane("TERM2"), dead=True, exit_code=-15, close_requested_at=1.4)
    store.sync(_Rows([dead]), {}, now=2.0)
    store._reset_state()                             # the observatory restarts
    store.sync(_Rows([dead]), {"TERM2": ""}, now=3.0)
    assert _read_meta(recdir, "TERM2") is None, "a sealed pane must not get a new open row"
    assert [row["state"] for row in store.list_recordings()] == ["closed"]


def test_train_engine_closes_report_the_owner_close(monkeypatch):
    """Both engine kill paths tell the recorder, and only after ptyd says the kill worked."""
    from conveyor_engine import panes as _panes

    told, kill_reply = [], {"ok": True}
    monkeypatch.setattr(_panes.ptyd_client, "kill", lambda sid, force=False: kill_reply)
    monkeypatch.setattr(_panes.actions, "note_owner_closed_pane", told.append)
    transport = _panes.LiveTransport.__new__(_panes.LiveTransport)

    assert transport.close(_panes.PaneHandle(role="CO", runtime="", session_id="s1", cwd=""))["ok"]
    assert told == ["s1"]

    monkeypatch.setattr(_panes._runs, "read_run", lambda run_id: {"panes": {"AU": "s2"}})
    monkeypatch.setattr(_panes._runs, "mark_pane_closed", lambda run_id, role: None)
    assert _panes.close_run_panes("run-1") == 1
    assert told == ["s1", "s2"]

    kill_reply = {"ok": False, "error": "ptyd unreachable"}
    transport.close(_panes.PaneHandle(role="CO", runtime="", session_id="s3", cwd=""))
    assert told == ["s1", "s2"]


def test_untrusted_empty_enumeration_cannot_crash_seal(recdir):
    pane = _pane("SAFE1")
    store.sync([pane], {"SAFE1": "still alive"}, now=1.0)

    class FailedRows(list):
        enumeration_ok = False

    store.sync(FailedRows(), {}, now=2.0)
    store.sync(FailedRows(), {}, now=3.0)
    assert _read_meta(recdir, "SAFE1") is not None
    assert _read_meta(recdir, "SAFE1", closed=True) is None


def test_seal_collision_suffix(recdir):
    """A re-used sid that closed before gets a -2 suffix; never overwrites (§10)."""
    p = _pane("S1")
    store.sync([p], {"S1": "first life"}, now=1.0)
    store.sync([], {}, now=2.0); store.sync([], {}, now=3.0)        # seal #1 -> closed/S1
    store.sync([p], {"S1": "second life"}, now=4.0)
    store.sync([], {}, now=5.0); store.sync([], {}, now=6.0)        # seal #2 -> closed/S1-2
    assert (recdir / "closed" / "S1.log").read_text(encoding="utf-8") == "first life\n"
    assert (recdir / "closed" / "S1-2.log").read_text(encoding="utf-8") == "second life\n"


# ---- reader retry across in-flight seal ------------------------------------

def test_tail_lines_open_then_closed(recdir):
    p = _pane("S1")
    store.sync([p], {"S1": "alpha\nbeta"}, now=1.0)
    assert store.tail_lines("S1") == ["alpha", "beta"]        # served from open/
    store.sync([], {}, now=2.0); store.sync([], {}, now=3.0)  # seal
    assert store.tail_lines("S1") == ["alpha", "beta"]        # now served from closed/
    assert store.tail_lines("S1", n=1) == ["beta"]


def test_tail_info_open_then_closed(recdir):
    assert store.tail_info("nope") == {"size": 0, "mtime": 0.0, "exists": False}
    p = _pane("S1")
    store.sync([p], {"S1": "alpha\nbeta"}, now=1.0)
    info = store.tail_info("S1")                 # served from open/
    assert info["exists"] is True and info["size"] > 0 and info["mtime"] > 0
    store.sync([], {}, now=2.0); store.sync([], {}, now=3.0)  # seal → closed/
    info2 = store.tail_info("S1")
    assert info2["exists"] is True and info2["size"] > 0   # still statted after seal


def test_tail_info_traversal_sid_degrades(recdir):
    assert store.tail_info("../../etc/passwd") == {"size": 0, "mtime": 0.0, "exists": False}


def test_has_open_and_closed(recdir):
    assert store.has("nope") is False
    p = _pane("S1")
    store.sync([p], {"S1": "x"}, now=1.0)
    assert store.has("S1") is True
    store.sync([], {}, now=2.0); store.sync([], {}, now=3.0)
    assert store.has("S1") is True   # still found after seal


# ---- retention -------------------------------------------------------------

def test_retention_age_purge(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 1)
    p = _pane("S1")
    store.sync([p], {"S1": "old"}, now=0.0)
    store.sync([], {}, now=1.0); store.sync([], {}, now=2.0)   # seal at t=2 (closed_at=2)
    assert (recdir / "closed" / "S1.meta.json").exists()
    # a fresh sync >1 day later (and >1h after the last retention run) purges the old closed item.
    later = 2.0 + 2 * 86400.0
    store._last_retention = 0.0   # allow the time-gated phase to run again
    store.sync([_pane("S2")], {"S2": "new"}, now=later)
    assert not (recdir / "closed" / "S1.meta.json").exists()
    assert not (recdir / "closed" / "S1.log").exists()


def test_retention_size_purge_oldest_first(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_RETAIN_DAYS", 3650)        # age won't trigger
    monkeypatch.setattr(config, "RECORDER_FRAME_TAIL_LINES", 100000)
    # Disable the open rolling-tail here so the budget math (below) is about retention, not the cap.
    monkeypatch.setattr(config, "RECORDER_OPEN_TAIL_BYTES", 100 * 1024 * 1024)
    monkeypatch.setattr(config, "RECORDER_OPEN_TAIL_LINES", 10_000_000)
    # Each log dwarfs the meta/registry (~50KB) so the budget math is dominated by the logs:
    # a 75KB budget holds ONE recording (~50KB) but not TWO (~100KB) -> the size purge drops
    # only the OLDEST (S1) and stops once back under budget (S2 survives). Lines are DISTINCT so the
    # de-noise consecutive-dup collapse doesn't shrink them.
    big = "\n".join(f"line {i} " + "x" * 92 for i in range(500))   # ~50 KB log, distinct lines
    store.sync([_pane("S1")], {"S1": big}, now=10.0)
    store.sync([], {}, now=11.0); store.sync([], {}, now=12.0)       # S1 closed_at=12
    monkeypatch.setattr(config, "RECORDER_DIR_MAX_BYTES", 75 * 1024)
    store._last_retention = 0.0
    store.sync([_pane("S2")], {"S2": big}, now=20.0)
    store.sync([], {}, now=21.0)
    store._last_retention = 0.0
    store.sync([], {}, now=22.0)                                     # S2 closed_at=22, over budget
    store._last_retention = 0.0
    store.sync([], {}, now=23.0)                                     # purge oldest (S1)
    assert not (recdir / "closed" / "S1.log").exists()
    assert (recdir / "closed" / "S2.log").exists()


# ---- registry rows + rotation ----------------------------------------------

def test_registry_rows(recdir):
    p = _pane("S1")
    store.sync([p], {"S1": "x"}, now=1.0)
    store.sync([], {}, now=2.0); store.sync([], {}, now=3.0)
    evs = [json.loads(l)["ev"] for l in (recdir / "registry.jsonl").read_text(encoding="utf-8").splitlines()]
    assert evs == ["seen", "sealed"]


def test_registry_rotation(recdir, monkeypatch):
    monkeypatch.setattr(config, "REGISTRY_MAX_BYTES", 200)
    # generate many registry rows (each seen+sealed) until past the cap
    for i in range(40):
        sid = f"R{i}"
        store.sync([_pane(sid)], {sid: "x"}, now=float(i * 10))
        store.sync([], {}, now=float(i * 10 + 1))
        store.sync([], {}, now=float(i * 10 + 2))
    store._last_retention = 0.0
    store.sync([], {}, now=100000.0)   # trigger retention -> rotation
    assert (recdir / "registry.jsonl.1").exists()


# ---- atomic meta on injected failure ---------------------------------------

def test_atomic_meta_no_partial_on_failure(recdir, monkeypatch):
    """If os.replace fails mid meta-write, no partial/half-written meta is left, and the
    next sync still works (sync never raises — R2/R6)."""
    p = _pane("S1")
    real_replace = store.os.replace
    calls = {"n": 0}

    def boom(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("injected replace failure")
        return real_replace(src, dst)

    monkeypatch.setattr(store.os, "replace", boom)
    store.sync([p], {"S1": "x"}, now=1.0)   # first meta write fails inside the guard
    # the tmp file must NOT linger as a stray .meta.json.*.tmp
    leftovers = list((recdir / "open").glob("*.tmp")) if (recdir / "open").exists() else []
    assert leftovers == []
    monkeypatch.setattr(store.os, "replace", real_replace)
    store.sync([p], {"S1": "x\ny"}, now=2.0)   # recovers cleanly
    # sync swallowed the failure; the pane re-registers cleanly on the next pass


# ---- disabled kill-switch --------------------------------------------------

def test_disabled_is_total_noop(recdir, monkeypatch):
    monkeypatch.setattr(config, "RECORDER_ENABLED", False)
    store.sync([_pane("S1")], {"S1": "x"}, now=1.0)
    # NO dir creation at all when disabled (kill-switch)
    assert not (recdir / "open").exists()
    assert not (recdir).exists() or list(recdir.iterdir()) == []
    assert store.tail_lines("S1") == []
    assert store.has("S1") is False
    assert store.list_recordings() == []
    assert store.get_recording("S1") is None
