"""Local-LLM head history reuses the shared Lab run-store (llm_lab/runs/).

Local-LLM conversations are created, listed, read and deleted through the existing runs API,
with the .md + .meta sidecars persisted and cleaned up on delete — no second history store.
(The browser /talk head-phase wiring this file also pinned was retired on 2026-10-30 with the
browser HologramChat; the desktop app drives its heads now.)
"""
from __future__ import annotations

from llm_lab.runs import (
    append_event, delete_session, list_sessions, read_session,
)


def test_local_llm_history_round_trip_reuses_lab_store(tmp_path):
    """A HoloChat local-LLM turn persists to the shared store exactly like a Lab
    chat: slim .jsonl + .md transcript + .meta.jsonl sidecar; listed/read/deleted
    through the same runs API (no separate HoloChat store)."""
    runs_dir = tmp_path / "runs"
    sid = "holo_local_llm_roundtrip"

    # Mirror what /api/lab/chat writes: a user turn with sampling metadata, then an
    # assistant turn with usage metadata. Metadata is diverted to the .meta sidecar.
    append_event(runs_dir, sid, {
        "event": "user_message", "role": "user", "content": "bake me an idea",
        "sampling": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 512},
    })
    append_event(runs_dir, sid, {
        "event": "assistant_message", "role": "assistant", "content": "here is a clean spec",
        "usage": {"prompt_tokens": 12, "completion_tokens": 5},
    })

    # Slim conversation record + human-readable transcript + metadata sidecar all exist.
    assert (runs_dir / f"{sid}.jsonl").exists()
    assert (runs_dir / f"{sid}.md").exists()
    assert (runs_dir / f"{sid}.meta.jsonl").exists()

    # LIST — surfaces via the same list the Lab "Recent chats" uses (sidecars skipped).
    ids = [s["id"] for s in list_sessions(runs_dir)]
    assert ids == [sid]

    # READ — clean role-tagged turns, no sampling/usage noise in the main record.
    rows = read_session(runs_dir, sid)
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert all("sampling" not in r and "usage" not in r for r in rows)

    # DELETE — removes the .jsonl AND its .md + .meta.jsonl sidecars.
    assert delete_session(runs_dir, sid) is True
    assert not (runs_dir / f"{sid}.jsonl").exists()
    assert not (runs_dir / f"{sid}.md").exists()
    assert not (runs_dir / f"{sid}.meta.jsonl").exists()
    assert read_session(runs_dir, sid) == []
