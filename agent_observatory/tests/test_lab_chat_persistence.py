"""LLM Lab chat — role-tagging + full-reply persistence test.

P0 fix for the Lab chat transcript:

  Bug 1: turns weren't clearly separated. The Lab only persisted a single
         ``user_message`` event per turn that bundled the CUMULATIVE
         ``messages[]`` array — so on reload every earlier turn was
         replayed again and again, blur + duplication.
  Bug 2: long AI replies weren't fully visible. The assistant reply was
         never persisted as its own event, so on reload it simply wasn't
         there.

This test stubs the upstream llama-server with httpx.MockTransport (no GPU,
no real model) and exercises ``chat._stream_chat_impl`` end-to-end. It
verifies that after a multi-turn chat the on-disk JSONL has EXACTLY one
role-tagged record per turn, with the full assistant reply collapsed into
a single record (no token-delta fragments), and that a long assistant
reply persists end-to-end with no truncation.

It also guards the legacy ``runs.read_session`` reader — older JSONL files
with the old ``{event:\"user_message\", messages:[...]}\" shape must still
be readable (the frontend's ``replaySession`` does the legacy-shape
adaptation; persistence-side we only need to be able to *read* them).
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest


_ROOT = Path(__file__).resolve().parent.parent
_OBSERVATORY = _ROOT
if str(_OBSERVATORY) not in sys.path:
    sys.path.insert(0, str(_OBSERVATORY))

from llm_lab import chat as chat_mod  # noqa: E402
from llm_lab.runs import append_event, read_session  # noqa: E402


def _sse(*chunks: str) -> bytes:
    """Build an OpenAI-compat SSE byte stream from a list of frame strings.

    Each chunk is emitted as one ``data: <json>\\n\\n`` SSE event, mimicking
    the deltas a real upstream llama-server emits.
    """
    parts = []
    for c in chunks:
        parts.append(f"data: {c}\n\n".encode("utf-8"))
    parts.append(b"data: [DONE]\n\n")
    return b"".join(parts)


def _delta_frame(content: str, finish_reason: str | None = None) -> str:
    """Build a single OpenAI-compat chat completion chunk JSON string."""
    obj = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "choices": [
            {
                "index": 0,
                "delta": {"content": content} if content else {},
                "finish_reason": finish_reason,
            }
        ],
    }
    return json.dumps(obj)


def _usage_frame(prompt_tokens: int, completion_tokens: int) -> str:
    obj = {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "choices": [],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return json.dumps(obj)


def _install_mock_upstream(monkeypatch: pytest.MonkeyPatch, sse_body: bytes):
    """Replace ``chat.httpx.AsyncClient`` with one that returns ``sse_body``."""
    real_async_client = httpx.AsyncClient  # capture BEFORE patching

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body,
        )

    def _factory(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = httpx.MockTransport(_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(chat_mod.httpx, "AsyncClient", _factory)


async def _drain(gen):
    """Collect all bytes from an async generator into a list of SSE frames."""
    out = []
    async for blob in gen:
        out.append(blob)
    return out


def test_one_record_per_assistant_turn_no_token_delta_fragments(tmp_path, monkeypatch):
    """A short multi-token reply collapses into EXACTLY ONE slim assistant
    record. Token-deltas NEVER leak into storage. The main JSONL has only
    role/content/ts; usage goes to the .meta.jsonl sidecar."""
    runs_dir = tmp_path / "runs"
    sse = _sse(
        _delta_frame("Hello"),
        _delta_frame(", "),
        _delta_frame("world!"),
        _usage_frame(prompt_tokens=7, completion_tokens=4),
    )
    _install_mock_upstream(monkeypatch, sse)

    session_id = "test_session_short"

    async def _run():
        return await _drain(chat_mod.stream_chat(
            base_url="http://upstream.test",
            messages=[{"role": "user", "content": "say hi"}],
            temperature=0.7, top_p=0.95, max_tokens=64,
            enable_thinking=False, session_id=session_id, runs_dir=runs_dir,
        ))

    asyncio.run(_run())

    rows = [json.loads(l) for l in (runs_dir / f"{session_id}.jsonl").read_text(encoding="utf-8").splitlines()]
    # New slim format: filter by role, not by event key.
    assistant_rows = [r for r in rows if r.get("role") == "assistant"]
    assert len(assistant_rows) == 1, (
        f"expected exactly 1 assistant record; got {len(assistant_rows)}: {assistant_rows!r}"
    )
    assert assistant_rows[0]["role"] == "assistant"
    assert assistant_rows[0]["content"] == "Hello, world!"
    assert "ts" in assistant_rows[0]
    # event/usage must NOT be in the slim main JSONL.
    assert "event" not in assistant_rows[0]
    assert "usage" not in assistant_rows[0]
    # usage lives in the .meta sidecar.
    meta_path = runs_dir / f"{session_id}.meta.jsonl"
    assert meta_path.exists(), ".meta.jsonl sidecar should be written"
    meta_rows = [json.loads(l) for l in meta_path.read_text(encoding="utf-8").splitlines()]
    assert any(r.get("role") == "assistant" and "usage" in r for r in meta_rows)


def test_user_message_record_holds_only_the_new_turn_not_cumulative(tmp_path, monkeypatch):
    """The Lab stores each turn as one SLIM record: role + content only.
    No cumulative messages[], no event key, no sampling/usage in main JSONL.
    Sampling goes to .meta.jsonl; usage goes to .meta.jsonl."""
    runs_dir = tmp_path / "runs"
    sid = "test_user_only"

    # 1) Persist the user side the same way the router now does.
    append_event(runs_dir, sid, {
        "event": "user_message",
        "role": "user",
        "content": "How are you?",
        "sampling": {"temperature": 0.7, "top_p": 0.95, "max_tokens": 4096,
                     "enable_thinking": False},
    })
    # 2) Drive the streaming reply.
    sse = _sse(
        _delta_frame("Doing "), _delta_frame("well."),
        _usage_frame(prompt_tokens=12, completion_tokens=3),
    )
    _install_mock_upstream(monkeypatch, sse)

    async def _run():
        return await _drain(chat_mod.stream_chat(
            base_url="http://upstream.test",
            messages=[
                {"role": "system", "content": "you are helpful"},
                {"role": "user", "content": "How are you?"},
            ],
            temperature=0.7, top_p=0.95, max_tokens=4096,
            session_id=sid, runs_dir=runs_dir,
        ))

    asyncio.run(_run())

    rows = [json.loads(l) for l in (runs_dir / f"{sid}.jsonl").read_text(encoding="utf-8").splitlines()]
    # Exactly TWO slim records: one user turn, one assistant turn.
    assert len(rows) == 2, f"expected 2 records, got {len(rows)}: {rows!r}"
    user, asst = rows[0], rows[1]

    # Main JSONL must be slim: no cumulative messages[], no event key, no metadata.
    assert "messages" not in user, (
        "user record must NOT carry the cumulative messages[] array"
    )
    assert "event" not in user, "event key must be absent from slim JSONL"
    assert "sampling" not in user, "sampling must be in .meta.jsonl, not main JSONL"
    assert user["role"] == "user"
    assert user["content"] == "How are you?"

    assert "event" not in asst, "event key must be absent from slim JSONL"
    assert "usage" not in asst, "usage must be in .meta.jsonl, not main JSONL"
    assert asst["role"] == "assistant"
    assert asst["content"] == "Doing well."

    # Metadata sidecar must have been written.
    meta_path = runs_dir / f"{sid}.meta.jsonl"
    assert meta_path.exists(), ".meta.jsonl sidecar expected"
    meta_rows = [json.loads(l) for l in meta_path.read_text(encoding="utf-8").splitlines()]
    assert len(meta_rows) == 2
    assert meta_rows[0]["role"] == "user" and "sampling" in meta_rows[0]
    assert meta_rows[1]["role"] == "assistant" and "usage" in meta_rows[1]


def test_long_assistant_reply_persists_end_to_end_no_truncation(tmp_path, monkeypatch):
    """A reply of ~50_000 chars streams in across many deltas; one record
    must persist containing the full joined text — no truncation, no
    per-fragment rows."""
    runs_dir = tmp_path / "runs"
    sid = "test_long"
    full = "lorem ipsum dolor sit amet " * 5000        # ~135_000 chars
    # Build deltas of ~40 chars each so it's clearly many fragments.
    step = 40
    chunks = [_delta_frame(full[i:i + step]) for i in range(0, len(full), step)]
    chunks.append(_usage_frame(prompt_tokens=8, completion_tokens=len(full.split())))
    _install_mock_upstream(monkeypatch, _sse(*chunks))

    async def _run():
        return await _drain(chat_mod.stream_chat(
            base_url="http://upstream.test",
            messages=[{"role": "user", "content": "go long"}],
            temperature=0.7, top_p=0.95, max_tokens=200_000,
            session_id=sid, runs_dir=runs_dir,
        ))

    asyncio.run(_run())

    rows = [json.loads(l) for l in (runs_dir / f"{sid}.jsonl").read_text(encoding="utf-8").splitlines()]
    # New slim format: filter by role, not by event key.
    asst_rows = [r for r in rows if r.get("role") == "assistant"]
    # ONE slim record (not 13_500 fragment rows).
    assert len(asst_rows) == 1, f"expected exactly 1 record, got {len(asst_rows)}"
    assert asst_rows[0]["content"] == full, (
        f"assistant content truncated: stored {len(asst_rows[0]['content'])} "
        f"chars vs expected {len(full)}"
    )
    assert len(asst_rows[0]["content"]) > 100_000


def test_legacy_jsonl_files_still_readable(tmp_path):
    """Backwards-compat: old JSONL files (written before the slim format)
    may contain ``{event:"user_message", messages:[...]}`` rows. read_session
    must not crash on those — the frontend handles legacy replay rendering.

    We write the legacy data DIRECTLY to the file (bypassing append_event)
    to simulate a file produced by an older version of the Lab.
    """
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    sid = "legacy"
    legacy = {
        "ts": 1700000000.0,
        "event": "user_message",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
            {"role": "user", "content": "how are you?"},
        ],
        "sampling": {"temperature": 0.7, "top_p": 0.95,
                     "max_tokens": 4096, "enable_thinking": False},
    }
    # Write as the old code did — directly, with all fields.
    (runs_dir / f"{sid}.jsonl").write_text(
        json.dumps(legacy) + "\n", encoding="utf-8"
    )
    events = read_session(runs_dir, sid)
    assert len(events) == 1
    assert events[0]["event"] == "user_message"
    assert "messages" in events[0]
    assert len(events[0]["messages"]) == 4


def test_no_session_id_means_no_persistence(monkeypatch, tmp_path):
    """A stream with no session_id still streams tokens fine but writes
    NO JSONL rows (defensive — ensures we don't accidentally litter the
    runs dir with anonymous files)."""
    runs_dir = tmp_path / "runs"
    sse = _sse(_delta_frame("hi"), _usage_frame(prompt_tokens=1, completion_tokens=1))
    _install_mock_upstream(monkeypatch, sse)

    async def _run():
        return await _drain(chat_mod.stream_chat(
            base_url="http://upstream.test",
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.7, top_p=0.95, max_tokens=16,
            session_id="",               # <-- no session
            runs_dir=runs_dir,
        ))

    asyncio.run(_run())

    # No file should have been created.
    assert list(runs_dir.glob("*.jsonl")) == [], "no JSONL expected without session_id"
