"""HA-T-0.2 — agent loop + reflection + append-only JSONL transcript, against the REAL :8090 model.

No model/fs mocks: a real throwaway git repo (``repo_fixture``) + the live model drive the loop.

  (a) the loop terminates on a real ``finish`` / no-action — never on ``max_steps``;
  (b) the target file on disk reflects the edit the model made;
  (c) ``transcript.jsonl`` has a strictly-monotonic ``seq`` and reconstructs the EXACT message list
      that was sent each turn (byte-identical, from the stored fields alone);
  (d) reflection sub-assert: a seeded wrong first action produces a teaching observation and the loop
      either self-corrects or stops on the bound — it never runs unbounded.

NOTE: HA-0.5 ships the SEARCH/REPLACE ``edit_file`` engine; the plan's "seed one wrong SEARCH" variant
of (d) lands in HA-T-0.5. Here the loop's recovery path is proven generically with a real tool's
teaching error (a mistyped filename), which exercises the same reflect→correct machinery.
"""
from __future__ import annotations

from holo_army.wavefront.loop import controller as ctrl
from holo_army.wavefront.loop.controller import new_session, run_turn
from holo_army.wavefront.loop.reflect import Reflector, corrective_observation
from holo_army.wavefront.model.client import Reply
from holo_army.wavefront.tools.parse import Action
from holo_army.wavefront.transcript import read_events, reconstruct_messages

CLEAN_STOPS = {"finish", "no_action"}


def test_ha_t_0_2_loop_edits_and_finishes(repo_fixture, require_live_model, tmp_path):
    caps = require_live_model
    repo = repo_fixture({"README.md": "# Project\nhello\n"})
    s = new_session(repo, sessions_root=tmp_path / "sessions", caps=caps, auto_approve_exec=True)

    res = run_turn(
        s,
        "Append a new line containing exactly `# touched` to the end of README.md using the "
        "write_file tool (read it first so you keep the existing content), then call finish.",
        max_steps=10,
    )

    # (a) healthy termination, not the step cap.
    assert res.stop_reason in CLEAN_STOPS, f"loop did not stop cleanly: {res}"

    # (b) the edit actually landed on disk.
    assert (repo / "README.md").read_text().rstrip().endswith("# touched"), \
        repr((repo / "README.md").read_text())

    # (c) transcript: monotonic, gapless seq; the right events present.
    evs = read_events(s.store.path)
    seqs = [e["seq"] for e in evs]
    assert seqs == list(range(1, len(seqs) + 1)), f"seq not monotonic/gapless: {seqs}"
    types = [e["type"] for e in evs]
    assert "tool_call" in types and "tool_result" in types
    assert any(e["type"] == "finish" for e in evs)
    # a write happened (write_file or, if the model chose bash, an exec) — at least one ok result
    assert any(e.get("type") == "tool_result" and e.get("ok") for e in evs)

    # (c continued) every assistant turn reconstructs the EXACT prompt that produced it.
    assistant_seqs = [e["seq"] for e in evs if e["type"] == "assistant"]
    assert len(assistant_seqs) == len(s.sent_prompts)
    for i, seq in enumerate(assistant_seqs):
        rebuilt = reconstruct_messages(evs, before_seq=seq)
        assert rebuilt == s.sent_prompts[i], f"turn {i}: reconstructed prompt != what was sent"


def test_ha_t_0_2_reflection_self_corrects(repo_fixture, require_live_model, tmp_path):
    """Seed a deliberately-wrong first action with the loop's OWN machinery, then prove the REAL
    model self-corrects from the teaching observation."""
    caps = require_live_model
    repo = repo_fixture({"note.txt": "the secret is 42\n"})
    s = new_session(repo, sessions_root=tmp_path / "sessions", caps=caps, auto_approve_exec=True)

    # --- seed: a wrong read_file(notes.txt) that really misses, taught via the loop's real code ---
    ctrl._add(s, {"role": "user", "content": "Read note file and report its contents."}, "user")
    wrong = Action(name="read_file", arguments={"path": "notes.txt"}, source="json", id="call_seed")
    ctrl._add(s, ctrl._assistant_message(Reply(text=None), wrong), "assistant")
    obs, failed = ctrl._execute(s, wrong)            # real read_file -> "file not found" teaching
    assert failed and obs.startswith("error:")
    teach = corrective_observation(wrong.name, obs)
    ctrl._add(s, ctrl._tool_result_message(wrong, teach), "tool_result", name="read_file", ok=False)

    seed_failures = [e for e in read_events(s.store.path)
                     if e["type"] == "tool_result" and e.get("ok") is False]
    assert seed_failures, "the seeded wrong action did not produce a teaching tool_result"

    # --- recover: the live model continues from the seeded failure and finishes ---
    res = run_turn(
        s,
        "Your previous read failed: that file does not exist. Use ls to find the real filename, "
        "read it, then call finish with the contents.",
        max_steps=8,
        max_reflections=3,
    )

    assert res.stop_reason in CLEAN_STOPS, f"model did not self-correct to a clean stop: {res}"
    evs = read_events(s.store.path)
    # the model read the CORRECT file after the seed (a successful read_file result appears)
    assert any(e["type"] == "tool_result" and e.get("name") == "read_file" and e.get("ok")
               for e in evs), "no successful read after the seeded failure"
    # the bound is real: a separate, deterministic tripwire proves it never runs unbounded.


def test_ha_t_0_2_reflection_bound_is_enforced(repo_fixture, tmp_path):
    """Deterministic tripwire (BUILD_PLAN §0.2): an always-failing action stops at the bound,
    never unbounded. Uses a stub client only to force perpetual failure — no model behaviour."""
    repo = repo_fixture({"a.txt": "x\n"})

    class _AlwaysMissingClient:
        base_url = "http://127.0.0.1:8090/v1"

        def complete(self, messages, tools=None):  # always asks to read a non-existent file
            from holo_army.wavefront.model.client import ToolCall
            return Reply(text=None, tool_calls=[ToolCall(id="c", name="read_file",
                                                         arguments={"path": "ghost.txt"})])

    from holo_army.wavefront.model.caps import Caps
    caps = Caps(model="stub", family="qwen", native_tools=True, source="props")
    s = new_session(repo, sessions_root=tmp_path / "sessions", caps=caps,
                    client=_AlwaysMissingClient())
    res = run_turn(s, "read ghost.txt", max_steps=50, max_reflections=3)
    assert res.stop_reason == "reflect_exhausted", res
    failed = [e for e in read_events(s.store.path)
              if e["type"] == "tool_result" and e.get("ok") is False]
    assert len(failed) <= 3 + 1, f"reflection ran past its bound: {len(failed)}"
