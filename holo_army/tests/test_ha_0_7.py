"""HA-T-0.7 — the append-only JSONL transcript spine, as a first-class, independently-tested artifact.

HA-0.2 builds the store; this is its own gate. On a real 3-tool :8090 session we **independently
re-parse** ``transcript.jsonl`` and assert the contract from BUILD_PLAN HA-0.7 / 01_harness_anatomy §8:

  * ``seq`` is strictly increasing with NO gaps;
  * every ``tool_result`` references a prior ``tool_call`` (by ``tool_call_id`` on the JSON ceiling,
    by order+name on the TEXT floor — the route the served model actually takes is read, not assumed);
  * the reconstructed message list (from the stored ``message`` fields alone) is byte-identical to a
    captured copy of exactly what was sent to the model each turn;
  * append-only durability: a transcript truncated mid-line (a process killed during a write) is still
    valid up to its last complete line — ``read_events`` stops at the torn line, never raises.

Plus a deterministic durability unit (no model) so the kill-durability assert can't be flaky.
"""
from __future__ import annotations

from holo_army.wavefront.loop.controller import new_session, run_turn
from holo_army.wavefront.transcript import read_events, reconstruct_messages
from holo_army.wavefront.transcript.store import TranscriptStore

CLEAN_STOPS = {"finish", "no_action"}


def _resolve_refs(evs):
    """Assert every tool_result references a prior tool_call (route-aware). Returns the count checked."""
    pending: list[dict] = []      # tool_calls seen but not yet matched to a result
    checked = 0
    for e in evs:
        t = e.get("type")
        if t == "tool_call":
            pending.append(e)
        elif t == "tool_result":
            assert pending, f"tool_result at seq {e['seq']} with no preceding tool_call"
            call = pending.pop(0)
            assert call["seq"] < e["seq"], "tool_result must follow its tool_call"
            # name must agree across the call/result pair
            assert call.get("name") == e.get("name"), (call.get("name"), e.get("name"))
            # CEILING route carries an explicit id channel — assert it matches when present.
            res_id = (e.get("message") or {}).get("tool_call_id")
            if res_id is not None:
                assert res_id == call.get("tool_call_id"), (res_id, call.get("tool_call_id"))
            checked += 1
    return checked


def test_ha_t_0_7_transcript_reconstructs_and_cross_references(repo_fixture, require_live_model, tmp_path):
    caps = require_live_model
    repo = repo_fixture({"README.md": "# Project\nhello\n"})
    s = new_session(repo, sessions_root=tmp_path / "sessions", caps=caps, auto_approve_exec=True)

    # A real ≥3-tool session: read, then write, then finish.
    res = run_turn(
        s,
        "Read README.md with read_file, then append a line `# touched` to it using write_file, then "
        "call finish.",
        max_steps=12,
    )
    assert res.stop_reason in CLEAN_STOPS, res

    # --- independently re-parse the durable file (not s.messages) ---
    evs = read_events(s.store.path)
    assert len(evs) >= 6, evs

    # (1) strictly-increasing, gapless seq.
    seqs = [e["seq"] for e in evs]
    assert seqs == list(range(1, len(seqs) + 1)), f"seq not strictly-increasing/gapless: {seqs}"

    # (2) at least 3 tool calls, each result references a prior call.
    n_calls = sum(1 for e in evs if e["type"] == "tool_call")
    assert n_calls >= 3, f"expected a >=3-tool session, saw {n_calls}"
    assert _resolve_refs(evs) == sum(1 for e in evs if e["type"] == "tool_result")

    # (3) every assistant turn's reconstructed prompt is byte-identical to what was actually sent.
    assistant_seqs = [e["seq"] for e in evs if e["type"] == "assistant"]
    assert len(assistant_seqs) == len(s.sent_prompts)
    for i, seq in enumerate(assistant_seqs):
        rebuilt = reconstruct_messages(evs, before_seq=seq)
        assert rebuilt == s.sent_prompts[i], f"turn {i}: reconstructed prompt != captured sent prompt"


def test_ha_t_0_7_durable_under_torn_final_line(tmp_path):
    """Append-only durability (deterministic, no model): a transcript whose last line was only
    half-written (process killed mid-fsync) is still readable up to its last COMPLETE line."""
    store = TranscriptStore(tmp_path / "sess")
    store.append("system", message={"role": "system", "content": "s"})
    store.append("user", message={"role": "user", "content": "u"})
    store.append("assistant", message={"role": "assistant", "content": "a"})
    good = read_events(store.path)
    assert [e["seq"] for e in good] == [1, 2, 3]

    # Simulate a crash mid-write: append a truncated, invalid JSON line with no newline.
    with open(store.path, "a", encoding="utf-8") as f:
        f.write('{"seq": 4, "type": "user", "messa')  # torn — never completed/flushed cleanly

    after = read_events(store.path)
    # The torn line is ignored; everything before it is intact (no raise, no data loss).
    assert [e["seq"] for e in after] == [1, 2, 3]
    assert after == good
