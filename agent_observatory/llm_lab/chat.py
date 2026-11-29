"""Streaming chat proxy to the Lab's llama-server.

Emits typed SSE frames the frontend consumes uniformly:

  {"type":"delta",        "content": "..."}
  {"type":"thinking",     "content": "..."}     # reasoning_content tokens
  {"type":"thinking_only", ...}                 # reply eaten by thinking
  {"type":"usage",        "prompt_tokens": ..., "completion_tokens": ...,
                          "ttft_ms": ..., "total_ms": ...}
  {"type":"error",        "message": "..."}
  {"type":"done"}

The upstream llama-server speaks OpenAI-compat SSE; we parse and re-emit
typed frames. `enable_thinking` toggles `chat_template_kwargs.enable_thinking`
(set false to disable a thinking model's  ̲  block).

Persistence: when `runs_dir` + `session_id` are provided, the stream writes
ONE `assistant_message` event to `<runs_dir>/<session_id>.jsonl` after the
reply finishes (full text — token-deltas are NOT persisted). The thinking
trace continues to go to `<session_id>.thinking.jsonl`. This is what gives
the Lab transcript one clean role-tagged record per turn.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import AsyncIterator

import httpx
from fastapi.responses import StreamingResponse

from . import server_ctl
from .config import RUNS_DIR
from .runs import append_event


def _sse(frame: dict) -> bytes:
    return f"data: {json.dumps(frame, ensure_ascii=False)}\n\n".encode()


def _safe_sid(session_id: str) -> bool:
    from llm_lab.runs import check_session_id
    try:
        check_session_id(session_id)
        return True
    except ValueError:
        return False


def _thinking_persist(runs_dir: Path, session_id: str, content: str) -> None:
    if not session_id or not content or not _safe_sid(session_id):
        return
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"{session_id}.thinking.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": time.time(), "round": 1, "content": content},
                           ensure_ascii=False) + "\n")


def _persist_assistant(
    runs_dir: Path,
    session_id: str,
    content: str,
    usage: dict,
) -> None:
    """Write ONE clean assistant_message record per assistant turn.

    Called exactly once per stream, after `done` — token-deltas are collapsed.
    No-ops when there is no session, or when the reply was empty (an empty
    assistant message is not persisted; the frontend still renders nothing).
    """
    if not session_id:
        return
    text = content or ""
    if not text.strip():
        return
    append_event(runs_dir, session_id, {
        "event": "assistant_message",
        "role": "assistant",
        "content": text,
        "usage": usage or {},
    })


async def stream_chat(
    base_url: str,
    messages: list[dict],
    temperature: float,
    top_p: float,
    max_tokens: int,
    enable_thinking: bool = False,
    session_id: str = "",
    runs_dir: Path | None = None,
) -> AsyncIterator[bytes]:
    """Register/unregister the stream so stop_lab can signal a clean end.

    `runs_dir` (default: package `RUNS_DIR`) is where the assistant_message
    event for this turn is persisted, one record per turn.
    """
    if runs_dir is None:
        runs_dir = RUNS_DIR
    server_ctl.register_stream(session_id)
    try:
        async for frame in _stream_chat_impl(
            base_url, messages, temperature, top_p, max_tokens,
            enable_thinking=enable_thinking, session_id=session_id,
            runs_dir=runs_dir,
        ):
            yield frame
    finally:
        server_ctl.unregister_stream(session_id)


async def _stream_chat_impl(
    base_url: str,
    messages: list[dict],
    temperature: float,
    top_p: float,
    max_tokens: int,
    enable_thinking: bool = False,
    session_id: str = "",
    runs_dir: Path | None = None,
) -> AsyncIterator[bytes]:
    if runs_dir is None:
        runs_dir = RUNS_DIR
    payload = {
        "model": "llm-lab",
        "messages": messages,
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_tokens,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
    }
    t_post = time.monotonic()
    ttft_ms: int | None = None
    prompt_tokens = 0
    completion_tokens = 0
    thinking_buf: list[str] = []
    content_buf: list[str] = []
    had_content = False
    decode_errs = 0

    timeout = httpx.Timeout(connect=5.0, read=600.0, write=10.0, pool=10.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        try:
            async with client.stream(
                "POST",
                f"{base_url.rstrip('/')}/v1/chat/completions",
                json=payload,
            ) as resp:
                if resp.status_code != 200:
                    body = await resp.aread()
                    yield _sse({"type": "error",
                                "message": f"upstream {resp.status_code}: "
                                           f"{body.decode('utf-8', 'replace')[:500]}"})
                    yield _sse({"type": "done"})
                    return

                buf = ""
                async for chunk in resp.aiter_bytes():
                    if server_ctl.is_stream_stopped(session_id):
                        yield _sse({"type": "error",
                                    "message": "Lab server stopped mid-stream "
                                               "(model swap or operator-initiated)."})
                        yield _sse({"type": "done"})
                        return
                    buf += chunk.decode("utf-8", errors="replace")
                    while True:
                        sep = buf.find("\n\n")
                        if sep < 0:
                            break
                        frame_text = buf[:sep]
                        buf = buf[sep + 2:]
                        for line in frame_text.split("\n"):
                            if not line.startswith("data:"):
                                continue
                            text = line[5:].strip()
                            if not text or text == "[DONE]":
                                continue
                            try:
                                obj = json.loads(text)
                            except json.JSONDecodeError:
                                decode_errs += 1
                                continue

                            if ttft_ms is None:
                                ttft_ms = int((time.monotonic() - t_post) * 1000)

                            usage = obj.get("usage")
                            if usage:
                                prompt_tokens += int(usage.get("prompt_tokens") or 0)
                                completion_tokens += int(usage.get("completion_tokens") or 0)

                            choices = obj.get("choices") or []
                            if not choices:
                                continue
                            delta = (choices[0].get("delta") or {})

                            # llama-server: reasoning_content · vLLM: reasoning
                            rc = delta.get("reasoning_content") or delta.get("reasoning")
                            if rc:
                                thinking_buf.append(rc)
                                yield _sse({"type": "thinking", "content": rc})

                            c = delta.get("content")
                            if c:
                                had_content = True
                                content_buf.append(c)
                                yield _sse({"type": "delta", "content": c})
        except httpx.HTTPError as e:
            yield _sse({"type": "error", "message": f"proxy error: {e!s}"})
            yield _sse({"type": "done"})
            return

    total_ms = int((time.monotonic() - t_post) * 1000)
    if thinking_buf:
        _thinking_persist(runs_dir, session_id, "".join(thinking_buf))
    if decode_errs > 0:
        yield _sse({"type": "error",
                    "message": f"upstream SSE frame parse failures: {decode_errs}"})
    if not had_content and thinking_buf:
        thinking_chars = sum(len(s) for s in thinking_buf)
        yield _sse({
            "type": "thinking_only",
            "reason": "empty_content",
            "thinking_chars": thinking_chars,
            "completion_tokens": completion_tokens,
            "hit_max_tokens": (max_tokens > 0 and completion_tokens >= max_tokens - 4),
        })

    usage_frame = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "ttft_ms": ttft_ms or 0,
        "total_ms": total_ms,
        "tool_calls": 0,
    }
    # Persist ONE clean assistant_message record per turn (collapsed, no token-deltas).
    _persist_assistant(runs_dir, session_id, "".join(content_buf), usage_frame)
    yield _sse({"type": "usage", **usage_frame})
    yield _sse({"type": "done"})


def sse_response(generator: AsyncIterator[bytes]) -> StreamingResponse:
    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
