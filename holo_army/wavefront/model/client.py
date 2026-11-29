"""The ONE place that talks HTTP to the local model (:8090/v1).

A single adapter (`Client.complete`) so swapping in pydantic-ai / smolagents later is a one-file
change. Hardened for llama.cpp's OpenAI-compat quirks (02_local_model_toolcalling.md §5):
  * tool-call `arguments` come back as a JSON *string* OR an already-parsed *object* (#20198) —
    `parse_reply` normalizes both and never raises on it.
  * `parallel_tool_calls=False` — one tool/turn is far more robust on weak local models.
  * parse failures are surfaced as `ToolCall.parse_error` (the loop turns them into a
    teaching observation and retries) rather than crashing the turn.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI

from .. import config


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict
    parse_error: str | None = None


@dataclass
class Reply:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    raw: Any = None


def _coerce_args(raw: Any) -> tuple[dict, str | None]:
    """Normalize a tool-call `arguments` payload to a dict. Tolerates str OR object."""
    if raw is None:
        return {}, None
    if isinstance(raw, dict):
        return raw, None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return {}, None
        try:
            obj = json.loads(s)
        except json.JSONDecodeError as e:
            return {}, f"invalid tool-call JSON: {e}"
        if not isinstance(obj, dict):
            return {}, f"tool-call arguments must be an object, got {type(obj).__name__}"
        return obj, None
    return {}, f"unexpected arguments type: {type(raw).__name__}"


def parse_reply(completion: Any) -> Reply:
    """Pure: turn an OpenAI-shaped completion into our Reply. The quirk-normalization point."""
    choice = completion.choices[0]
    msg = choice.message
    tool_calls: list[ToolCall] = []
    for tc in (getattr(msg, "tool_calls", None) or []):
        fn = tc.function
        args, err = _coerce_args(getattr(fn, "arguments", None))
        tool_calls.append(
            ToolCall(id=getattr(tc, "id", "") or "", name=fn.name, arguments=args, parse_error=err)
        )
    return Reply(
        text=getattr(msg, "content", None),
        tool_calls=tool_calls,
        finish_reason=getattr(choice, "finish_reason", None),
        raw=completion,
    )


class Client:
    def __init__(self, base_url: str | None = None, model: str | None = None,
                 api_key: str | None = None, timeout: float | None = None,
                 max_retries: int | None = None):
        self.base_url = base_url or config.MODEL_BASE_URL
        self.model = model or config.MODEL_NAME
        self._client = OpenAI(
            base_url=self.base_url,
            api_key=api_key or config.MODEL_API_KEY,
            timeout=timeout or config.REQUEST_TIMEOUT,
            # The SDK retries transient transport errors (connect/timeout) and 429/5xx with backoff.
            # One local llama-server is shared by every soldier, so it briefly refuses under burst load.
            max_retries=config.MAX_RETRIES if max_retries is None else max_retries,
        )

    def _ensure_model(self) -> str:
        if not self.model:
            try:
                self.model = self._client.models.list().data[0].id
            except Exception:
                self.model = "local"
        return self.model

    def complete(self, messages, tools=None, tool_choice=None,
                 temperature: float | None = None, max_tokens: int | None = None) -> Reply:
        kwargs: dict[str, Any] = {
            "model": self._ensure_model(),
            "messages": messages,
            "temperature": config.TEMPERATURE if temperature is None else temperature,
        }
        mt = max_tokens if max_tokens is not None else config.MAX_TOKENS
        if mt:
            kwargs["max_tokens"] = mt
        if tools:
            kwargs["tools"] = tools
            kwargs["parallel_tool_calls"] = False  # robust on local models (02 §5)
            if tool_choice is not None:
                kwargs["tool_choice"] = tool_choice
        return parse_reply(self._client.chat.completions.create(**kwargs))
