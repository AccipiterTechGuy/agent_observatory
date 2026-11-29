"""The transcript store writes an exact epoch ``at`` next to the whole-second ``ts``.

The Observatory tells a person's goal from a machine's by ordering wavefront's read of the line
against the moment the line was submitted (agent_observatory/observatory/wavefront_session.py);
a whole second cannot order them (AU re-audit 2026-10-26: a machine "hi" read 0.7 s before a
person's identical line was committed took the person's identity).
"""
import json

from holo_army.wavefront.transcript.store import TranscriptStore, read_events


def test_every_event_carries_the_exact_instant_of_its_ts(tmp_path):
    store = TranscriptStore(tmp_path / "s", time_fn=lambda: 1793000000.123456)
    ev = store.append("user", message={"role": "user", "content": "hi"})
    assert ev["at"] == 1793000000.123 and isinstance(ev["at"], float)
    assert ev["ts"] == __import__("time").strftime(
        "%Y-%m-%dT%H:%M:%S", __import__("time").localtime(1793000000.123456))
    row = json.loads((tmp_path / "s" / "transcript.jsonl").read_text().splitlines()[0])
    assert row["at"] == ev["at"] and read_events(tmp_path / "s" / "transcript.jsonl")[0] == ev
