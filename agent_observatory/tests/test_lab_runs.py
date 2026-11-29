"""LLM Lab run-store API smoke tests.

This is the focused target named by the HoloChat P2 briefing. Deeper transcript
coverage lives in test_lab_transcript.py; this file keeps the shared list/read/delete
surface explicit for /talk.
"""
from __future__ import annotations

from llm_lab.runs import append_event, delete_session, list_sessions, read_session


def test_run_store_list_read_delete_round_trip(tmp_path):
    runs_dir = tmp_path / "runs"
    sid = "talk_local_roundtrip"

    append_event(runs_dir, sid, {"role": "user", "content": "hello"})
    append_event(runs_dir, sid, {"role": "assistant", "content": "hi"})

    assert [s["id"] for s in list_sessions(runs_dir)] == [sid]
    assert [row["role"] for row in read_session(runs_dir, sid)] == ["user", "assistant"]
    assert delete_session(runs_dir, sid) is True
    assert read_session(runs_dir, sid) == []


def test_run_store_rejects_path_traversal_delete(tmp_path):
    runs_dir = tmp_path / "runs"
    append_event(runs_dir, "safe", {"role": "user", "content": "x"})

    try:
        delete_session(runs_dir, "../safe")
    except ValueError as exc:
        assert "invalid session_id" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("path traversal delete should fail")

    assert read_session(runs_dir, "safe")
