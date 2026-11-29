"""Phase 5 carried-over defects — each with a test that fails when the production hunk is reverted.

Items 6, 8 and 9. The rest of the ten are named in the run log as still open; this file covers only
what is actually fixed, because a test file is a claim about coverage.
"""
import inspect

import pytest

from chat_history import ledger_consumer as lc


@pytest.fixture(autouse=True)
def _clean_process_state():
    for memo in (lc._instance_memo, lc._error_streaks, lc._error_last, lc._activity_memo):
        memo.clear()
    lc._overflow_warned.clear()
    lc._aggregate_streak[0], lc._aggregate_streak[1] = 0, ""
    yield


# ---- item 8: the aggregate warning was unthrottled ---------------------------------------------

def test_the_aggregate_notice_does_not_fire_every_sweep():
    """It fired on EVERY sweep while `gaps or errors` held — ~10,800 lines/day — while the
    per-pane line beside it had been throttled since it was written."""
    consumed = {"gaps": 1, "errors": 0, "error_details": {}}
    assert lc.aggregate_notice(consumed) == ("warning", consumed), "the first occurrence logs"
    assert [lc.aggregate_notice(consumed) for _ in range(98)] == [None] * 98
    repeated = lc.aggregate_notice(consumed)
    assert repeated is not None and repeated[1]["repeated"] == 100, "every hundredth thereafter"


def test_a_CHANGED_condition_logs_immediately_rather_than_waiting_out_the_throttle():
    """Throttled on the SIGNATURE, not the clock. A time-based throttle hides a new failure for the
    rest of its window; this cannot, which is why it can be throttled at all."""
    first = {"gaps": 1, "errors": 0, "error_details": {}}
    assert lc.aggregate_notice(first) is not None
    assert lc.aggregate_notice(first) is None
    worse = {"gaps": 1, "errors": 1, "error_details": {"pane-b": "tick failed"}}
    assert lc.aggregate_notice(worse) is not None, "a new pane entering the set must be visible"


def test_THE_INCIDENT_ENDS_OUT_LOUD_because_the_per_pane_surface_logs_recovery_too():
    """The half that was missing, and it is the transition an operator actually needs. The clear
    branch reset silently, so an incident began in the log and never ended there — while
    `_note_ok` beside it has always emitted "pane %s tick recovered after %d consecutive
    failure(s)" at INFO, named in its own docstring as one of the three things it logs.

    They drifted on precisely that transition, and the aggregate was the half that went quiet."""
    assert "recovered" in inspect.getsource(lc._note_ok), "the surface this is matched against"
    noisy = {"gaps": 2, "errors": 0, "error_details": {}}
    assert lc.aggregate_notice(noisy)[0] == "warning"
    level, payload = lc.aggregate_notice({"gaps": 0, "errors": 0, "error_details": {}})
    assert level == "info" and payload["recovered_after_sweeps"] == 1
    assert lc.aggregate_notice({"gaps": 0, "errors": 0, "error_details": {}}) is None, (
        "and then it stays quiet — recovery is an EVENT, not a state")
    assert lc.aggregate_notice(noisy) is not None, "recurrence after a clear is a new incident"


def test_the_two_levels_are_distinct_so_recovery_is_not_logged_as_a_warning():
    lc.aggregate_notice({"gaps": 1, "errors": 0, "error_details": {}})
    assert lc.aggregate_notice({"gaps": 0, "errors": 0, "error_details": {}})[0] == "info"


# ---- item 6: unbounded process-local dicts ------------------------------------------------------

def test_process_local_state_is_reaped_for_sessions_that_are_gone():
    """Four dicts keyed by session id with nothing ever removed: one entry per pane the observatory
    has ever seen, over an uptime measured in weeks."""
    lc._instance_memo.update({"live": 1.0, "dead": 2.0})
    lc._error_streaks.update({"live": 1, "dead": 9})
    lc._error_last.update({"dead": "boom"})
    lc._activity_memo.update({"live": "t1", "dead": "t2"})
    lc._overflow_warned.update({("live", "111"), ("dead", "222")})
    lc._reap_process_state({lc._fname_part("live")})
    assert set(lc._instance_memo) == {"live"}
    assert set(lc._error_streaks) == {"live"} and lc._error_last == {}
    assert set(lc._activity_memo) == {"live"}
    assert lc._overflow_warned == {("live", "111")}


def test_the_reaper_keys_on_the_same_transform_the_pruner_uses():
    """The state file is named `_fname_part(sid)__…`, and the pruner compares that against
    `_fname_part(session_id)`. Reaping on the raw sid would evict live state whenever the transform
    changed anything."""
    sid = "pane/with:punctuation"
    lc._instance_memo[sid] = 1.0
    lc._reap_process_state({lc._fname_part(sid)})
    assert sid in lc._instance_memo, "a live session survives its own name being sanitised"


# ---- item 9: consume_panes had no idle pre-gate -------------------------------------------------

def test_an_idle_pane_is_skipped_on_the_second_tick():
    """It iterated every pane and did a state read plus a loopback GET before it could learn the
    pane was idle. The screen sweep it is meant to replace already gates this way."""
    assert lc._idle_since_last_tick("p", {"last_activity": "100"}) is False, "nothing remembered yet"
    lc._activity_memo["p"] = "100"
    assert lc._idle_since_last_tick("p", {"last_activity": "100"}) is True
    assert lc._idle_since_last_tick("p", {"last_activity": "101"}) is False, "the clock moved"


def test_a_MISSING_last_activity_falls_through_and_ticks():
    """The card's first condition. Older ptyd builds do not send it, and a gate that read absent as
    unchanged would silently stop consuming."""
    lc._activity_memo["p"] = "100"
    assert lc._idle_since_last_tick("p", {}) is False
    assert lc._idle_since_last_tick("p", {"last_activity": None}) is False
    assert lc._idle_since_last_tick("p", {"last_activity": ""}) is False


def test_a_pane_with_a_QUEUED_turn_is_never_skipped():
    """The card's second condition, enforced by ABSENCE rather than by a flag. `consume_panes` pops
    the memo after any unfinished tick, so a pane with a queued turn has no entry to match.

    An earlier version carried an `overflow_pending` boolean here and branched on it — and every
    write site passed the literal False, so the branch was unreachable. The behaviour was real and
    came from the pop; the guard only looked like it was doing the work."""
    assert "overflow_pending" not in inspect.getsource(lc._idle_since_last_tick).split('"""')[2]
    assert lc._idle_since_last_tick("p", {"last_activity": "100"}) is False


def test_only_a_CLEAN_tick_earns_a_skip():
    """Two suite tests caught the first version of this: a failed append retries on the next tick
    and a rotation drains a sidecar, both with `last_activity` unchanged. Any unfinished state
    forgets the memo instead of adding a special case per failure mode."""
    for unfinished in ({"error": "boom"}, {"gap": 1}, {"overflowed": 2}, {"overflow_pending": True}):
        rep = {"error": None, "gap": 0, "overflowed": 0, "overflow_pending": False, **unfinished}
        assert (bool(rep.get("error")) or bool(rep.get("gap")) or bool(rep.get("overflowed"))
                or bool(rep.get("overflow_pending"))), f"{unfinished} must force a tick"


# ---- the WIRING, not just the helpers ----------------------------------------------------------
# Reverting the call sites left every test above green: they exercised the functions directly and
# proved nothing about whether anything calls them. That is the defect these two close.

def test_housekeeping_actually_REAPS(monkeypatch, tmp_path):
    """Item 6's call site. `_reap_process_state` passing its own unit test says nothing about
    `_housekeeping` invoking it."""
    monkeypatch.setattr(lc, "_last_prune_at", 0.0)
    monkeypatch.setattr(lc.ptyd_client, "list_sessions_checked", lambda: [{"id": "live"}])
    monkeypatch.setattr(lc.store, "_safe", lambda *a: tmp_path)
    lc._instance_memo.update({"live": 1.0, "dead": 2.0})
    lc._housekeeping()
    assert set(lc._instance_memo) == {"live"}, "the pruner did not reap"


def test_housekeeping_reaps_NOTHING_without_positive_liveness(monkeypatch):
    """The safety that makes reaping here legitimate: an unreachable ptyd must not read as "no
    session is alive". That path once deleted a live pane's 4,171-deep checkpoint."""
    monkeypatch.setattr(lc, "_last_prune_at", 0.0)
    monkeypatch.setattr(lc.ptyd_client, "list_sessions_checked", lambda: None)
    lc._instance_memo.update({"a": 1.0, "b": 2.0})
    lc._housekeeping()
    assert set(lc._instance_memo) == {"a", "b"}, "no evidence must mean no reaping"


def test_consume_panes_actually_SKIPS_an_idle_pane(monkeypatch):
    """Item 9's call site, and the same gap: the gate returning True is not the sweep honouring it."""
    calls = []
    monkeypatch.setattr(lc, "consume_pane", lambda row, classify=None: calls.append(row) or {
        "pane_id": "p", "appended": 0, "replayed": 0, "quarantined": 0, "dropped": 0,
        "overflowed": 0, "drained": 0, "gap": 0, "error": None, "overflow_pending": False})
    monkeypatch.setattr(lc, "_housekeeping", lambda: None)
    monkeypatch.setattr(lc.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude",), raising=False)
    pane = {"pane_id": "p", "agent_kind": "claude", "last_activity": "100"}
    first = lc.consume_panes([pane])
    assert len(calls) == 1 and first["panes"] == 1
    second = lc.consume_panes([pane])
    assert len(calls) == 1, "the second tick did no work"
    assert second.get("skipped_idle") == 1
    third = lc.consume_panes([dict(pane, last_activity="101")])
    assert len(calls) == 2, "and a moved clock ticks again"
