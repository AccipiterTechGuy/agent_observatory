"""Status-column derivation tests for the observatory.model.

`derive_status_workflow` is a pure function:
    any started agent without a matching result  -> RUNNING; else DONE.
"""
from __future__ import annotations

from observatory.model import (
    DONE,
    RUNNING,
    derive_status_workflow,
)


# =============================================================================
# workflow — running vs done
# =============================================================================

def test_workflow_done_all_results_in():
    started = {"a", "b", "c"}
    result = {"a", "b", "c"}
    assert derive_status_workflow(started_ids=started, result_ids=result) == DONE


def test_workflow_running_one_in_flight():
    started = {"a", "b", "c", "d"}
    result = {"a", "b", "c"}  # 'd' still running
    assert derive_status_workflow(started_ids=started, result_ids=result) == RUNNING


def test_workflow_empty_journal_is_done():
    assert derive_status_workflow(started_ids=set(), result_ids=set()) == DONE


def test_workflow_extra_results_still_done():
    # result for an id we didn't see 'started' (race) — started-result is empty -> DONE.
    started = {"a"}
    result = {"a", "b"}
    assert derive_status_workflow(started_ids=started, result_ids=result) == DONE


def test_workflow_golden_wf_27ac8528_is_done():
    # The real journal: 3 started + 3 result, all matched -> DONE.
    ids = {"adac051d5158fc981", "a76a41e9e1777ebee", "a959d14fc027aa6b1"}
    assert derive_status_workflow(started_ids=ids, result_ids=ids) == DONE
