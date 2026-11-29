"""Append-only JSONL transcript store (`sessions/<id>/transcript.jsonl`).

One event per line, a strictly-increasing `seq`, and **enough per line to reconstruct the exact
prompt that was sent to the model** (01_harness_anatomy.md §8). The contract:

  * Append-only — events are only ever added, never rewritten.
  * Durable — each line is flushed + fsync'd, so a process killed mid-session leaves a file that is
    valid up to its last *complete* line (a torn final line is ignored on read, not fatal).
  * Reconstructable — message-bearing events (`system|user|assistant|tool_result`) carry the literal
    OpenAI-shaped `message` dict that was appended to the conversation, so replaying them rebuilds the
    exact message list. `tool_call|finish|error` are annotation events (no `message`).

git-checkpoint-per-edit and the derived `transcript.md` are HA-1.2; this module is the JSONL spine.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

# Every event type the store emits.
EVENT_TYPES = ("system", "user", "assistant", "tool_call", "tool_result", "error", "finish")
# Event types that carry a `message` dict and therefore participate in prompt reconstruction.
_MESSAGE_EVENTS = frozenset({"system", "user", "assistant", "tool_result"})


class TranscriptStore:
    def __init__(self, session_dir: str | os.PathLike, *, time_fn=time.time):
        self.dir = Path(session_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "transcript.jsonl"
        self._time = time_fn
        # Resume the monotonic counter if appending to an existing transcript.
        self._seq = max((ev.get("seq", 0) for ev in read_events(self.path)), default=0)

    @property
    def seq(self) -> int:
        return self._seq

    def append(self, type: str, *, message: dict | None = None, **fields: Any) -> dict:
        """Append one event. `message` (if given) is the OpenAI dict added to the conversation."""
        self._seq += 1
        now = self._time()
        # `ts` is the human-readable second; `at` the same instant as epoch seconds (ms), so a
        # reader can order a goal against the moment its line was submitted (the Observatory
        # tells who wrote a goal by that order — a whole second cannot).
        ev: dict[str, Any] = {"seq": self._seq, "ts": self._iso(now), "at": round(now, 3),
                              "type": type}
        if message is not None:
            ev["message"] = message
        # Drop None-valued extras so lines stay lean and stable.
        ev.update({k: v for k, v in fields.items() if v is not None})
        line = json.dumps(ev, ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())  # durable: survives a kill right after this call
        return ev

    def events(self) -> list[dict]:
        return read_events(self.path)

    def _iso(self, now: float | None = None) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S",
                             time.localtime(self._time() if now is None else now))


def read_events(path: str | os.PathLike) -> list[dict]:
    """Parse the JSONL. A torn final line (process killed mid-write) is ignored, not fatal."""
    p = Path(path)
    if not p.exists():
        return []
    out: list[dict] = []
    with open(p, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                break  # incomplete trailing line — everything before it is still valid
    return out


def reconstruct_messages(events: list[dict], *, before_seq: int | None = None) -> list[dict]:
    """Rebuild the OpenAI message list from message-bearing events.

    With `before_seq`, include only events with `seq < before_seq` — i.e. the prompt that was *sent*
    to the model to produce the event at `before_seq`.
    """
    msgs: list[dict] = []
    for ev in events:
        if before_seq is not None and ev.get("seq", 0) >= before_seq:
            break
        if ev.get("type") in _MESSAGE_EVENTS and "message" in ev:
            msgs.append(ev["message"])
    return msgs
