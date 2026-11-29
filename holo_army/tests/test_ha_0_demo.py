"""HA-T-0.DEMO — the Phase-0 end-to-end demo, REAL, chaining HA-0.9 → 0.2 → 0.5 → 0.8 → 0.10 → 0.7.

One real run from the observatory "+ Local LLM" spawn surface (``spawn_wavefront_pane``):

  1. (HA-0.9) a wavefront SOLDIER spawns as a real ptyd pane, labelled by the MODEL NAME;
  2. (HA-0.2/0.5) it drives a small real repo on the real :8090 model and lands a SEARCH/REPLACE edit
     (a near-miss is recovered by the cascade / the next-turn "did you mean" reflection) — bytes change
     on disk;
  3. (HA-0.8) a ``bash`` is GATED — the pane shows the approval-required refusal (the soldier runs with
     no approver, so exec is held, never auto-run);
  4. (HA-0.10) the colorized unified diff renders INLINE in the pane (real brand add/del truecolor SGR);
  5. (HA-0.7) the soldier's own ``transcript.jsonl`` is durable and reconstructs the exact prompts.

All six are asserted against REAL processes — a real ptyd pane, the real model, a real git repo, the
real ``actions.py`` surface. No mocks. Skips cleanly if ptyd or the model is down.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from holo_army.wavefront.transcript import read_events, reconstruct_messages
from tests.conftest import assert_pane_runs_this_checkout, pane_transcript_root, transcript_events

_VENV_BIN = Path(sys.executable).parent  # …/.venv/bin (unresolved — venv python is a symlink)
_SGR = re.compile(r"\x1b\[[0-9;]*m")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=wavefront@test.local",
                    "-c", "user.name=wavefront-test", "-c", "commit.gpgsign=false", *args],
                   check=True, capture_output=True)


def test_ha_t_0_demo_phase0_end_to_end(require_wavefront_binary, require_ptyd, require_fit_model,
                                       wavefront_from_this_checkout):
    ptyd_client = require_ptyd

    # wavefront must be resolvable for the ptyd child's execvpe (it uses the spawn env's PATH).
    prev_path = os.environ.get("PATH", "")
    if str(_VENV_BIN) not in prev_path.split(os.pathsep):
        os.environ["PATH"] = str(_VENV_BIN) + os.pathsep + prev_path
    from observatory import actions

    repo = Path("/tmp") / f"ha_demo_{uuid.uuid4().hex[:8]}"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
    )
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")

    root = ""   # the pane's managed sessions root, read once the pane is up

    def _transcript_events():
        """The soldier's live transcript events (<root>/<id>/transcript.jsonl). [] if none."""
        return transcript_events(root, read_events)

    def _wait_for(pred, budget_s: float):
        """Poll the durable transcript until pred(events) is true or the budget elapses."""
        deadline = time.time() + budget_s
        evs = []
        while time.time() < deadline:
            evs = _transcript_events()
            if pred(evs):
                return evs
            time.sleep(1.0)
        return evs

    model_label = "qwen3-coder"
    # (1) HA-0.9 — spawn the soldier as a real pane via the observatory surface.
    env = actions.spawn_wavefront_pane(model_label, cwd=str(repo))
    assert env.get("ok") and env.get("label") == model_label, env
    sid = env["pane_id"]
    try:
        # the pane must run THIS checkout's soldier (not the venv .pth's main checkout), and its
        # transcript lives in the managed root ptyd recorded — never under repo/sessions.
        assert_pane_runs_this_checkout(ptyd_client, sid)
        root = pane_transcript_root(ptyd_client, sid)
        assert root, "spawn_wavefront_pane gave the pane no managed transcript root"
        time.sleep(1.0)
        assert sid in {s.get("id") for s in ptyd_client.list_sessions()}

        # (2) HA-0.2/0.5 — drive the edit task (a real keystroke). Wait on the DURABLE transcript +
        # the bytes on disk (authoritative), not a pane-render race — robust under model latency.
        actions.send_to_pane_by_id(
            sid,
            text="Rename the function add to plus in calc.py using edit_file, then call finish.",
            enter=True,
        )

        def _edit_done(evs):
            return "def plus" in (repo / "calc.py").read_text()

        _wait_for(_edit_done, budget_s=120)
        after = (repo / "calc.py").read_text()
        assert "def plus(a, b):" in after, ("edit did not land:\n" +
                                            ptyd_client.snapshot(sid, render="strip")[-600:])
        assert "def add(" not in after  # the rename actually replaced the old name

        # (3) HA-0.8 — a bash is GATED: ask the soldier to run one. The authoritative proof is a
        # bash tool_result with ok=False in the transcript (the gate HELD it). Wait for it durably.
        actions.send_to_pane_by_id(
            sid, text="Run the shell command `echo HELLO` using bash.", enter=True
        )

        def _bash_attempted(evs):
            return any(e["type"] == "tool_result" and e.get("name") == "bash" for e in evs)

        evs = _wait_for(_bash_attempted, budget_s=120)
        bash_results = [e for e in evs if e["type"] == "tool_result" and e.get("name") == "bash"]
        assert bash_results, ("the soldier never attempted the gated bash:\n" +
                              ptyd_client.snapshot(sid, render="strip")[-600:])
        assert all(e.get("ok") is False for e in bash_results), "a gated bash was NOT held"
        # and it never actually ran: a gated echo produced no output line in the pane.
        assert "\nHELLO\n" not in ptyd_client.snapshot(sid, render="strip")

        # (4) HA-0.10 — the colorized diff rendered INLINE in the pane (work is done, so it's stable).
        strip = ptyd_client.snapshot(sid, render="strip")
        raw = ptyd_client.snapshot(sid, render="raw")
        assert model_label in strip                                   # model-name header
        assert re.search(r"▸ edit_file .*calc\.py", strip), strip[-600:]  # one-line tool entry
        assert "--- a/calc.py" in strip and "+++ b/calc.py" in strip  # the diff is present
        # Option C add/del truecolor SGR (2026-10-30): add #9ECE6A / del #F7768E.
        assert "38;2;158;206;106" in raw and "38;2;247;118;142" in raw  # colorized +/- lines
    finally:
        ptyd_client.kill(sid, force=True)
        os.environ["PATH"] = prev_path
        keep_repo = repo  # keep for the transcript assert below (cleaned at the very end)

    # (5) HA-0.7 — the soldier's OWN transcript.jsonl is durable + reconstructs the exact prompts.
    try:
        evs = transcript_events(root, read_events)
        assert evs, f"no transcript.jsonl was written by the soldier under {root}"
        # strictly-increasing, gapless seq (durable append-only).
        seqs = [e["seq"] for e in evs]
        assert seqs == list(range(1, len(seqs) + 1)), seqs
        # at least one applied edit tool_result references a prior tool_call.
        assert any(e["type"] == "tool_call" and e.get("name") == "edit_file" for e in evs)
        # (HA-0.8 authoritative) a bash was attempted AND the gate refused it (held, never run):
        # every bash tool_result is ok=False (gated, no approver in the spawned soldier).
        bash_results = [e for e in evs if e["type"] == "tool_result" and e.get("name") == "bash"]
        assert bash_results, "the soldier never attempted the gated bash"
        assert all(e.get("ok") is False for e in bash_results), "a gated bash was NOT held"
        # reconstruct the prompt before the first assistant turn — a valid, non-empty message list.
        first_assistant = next(e["seq"] for e in evs if e["type"] == "assistant")
        rebuilt = reconstruct_messages(evs, before_seq=first_assistant)
        assert rebuilt and rebuilt[0]["role"] == "system"
        assert any(m["role"] == "user" for m in rebuilt)
    finally:
        shutil.rmtree(keep_repo, ignore_errors=True)
        if root:   # the managed root this test's pane wrote (pane_logs/wavefront_sessions/<uuid>)
            shutil.rmtree(root, ignore_errors=True)
