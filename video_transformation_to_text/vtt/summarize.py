"""One-paragraph + bullet summary via a LOCAL OpenAI-compatible LLM.

Prefers an already-loaded llama.cpp server (:8080) over Ollama (:11434) so a
batch summary is fast and doesn't cold-load a model into a busy GPU. Override
with env VTT_LLM_URL (an OpenAI-compatible /v1 base) and/or VTT_LLM_MODEL.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request

from .util import log

_CANDIDATES = [
    os.environ.get("VTT_LLM_URL"),
    "http://localhost:8080/v1",     # llama.cpp server (model usually already resident)
    "http://localhost:11434/v1",    # Ollama OpenAI-compatible endpoint
]


def _get_json(url: str, timeout: int = 6) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def find_llm() -> tuple[str, str] | None:
    """Return (base_url, model_id) for the first reachable endpoint, else None."""
    for base in [c for c in _CANDIDATES if c]:
        base = base.rstrip("/")
        try:
            data = _get_json(base + "/models")
            models = [m.get("id") for m in data.get("data", []) if m.get("id")]
            if models:
                env_model = os.environ.get("VTT_LLM_MODEL")
                return base, (env_model if env_model in models else models[0])
        except Exception:
            continue
    return None


def summarize(text: str, llm, max_chars: int = 12000) -> str | None:
    """Summarize transcript text. Returns clean summary or None on failure."""
    if not llm or not text.strip():
        return None
    base, model = llm
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": "You summarize video transcripts clearly and concisely."},
            {"role": "user", "content":
                "Summarize the transcript below. Output a one-paragraph TL;DR, then 3-5 key "
                "bullet points. No preamble.\n\nTRANSCRIPT:\n" + text.strip()[:max_chars]},
        ],
        "stream": False,
        "temperature": 0.2,
        "max_tokens": 900,
    }
    # `chat_template_kwargs` silences qwen3's <think> reasoning on llama.cpp, but
    # stock OpenAI / Ollama reject the non-standard field. Try with it first,
    # then cleanly retry without it (the <think> strip below still handles a
    # model that reasons anyway).
    for extra in ({"chat_template_kwargs": {"enable_thinking": False}}, {}):
        body = json.dumps({**payload, **extra}).encode()
        req = urllib.request.Request(base + "/chat/completions", data=body,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.loads(r.read().decode())
            out = d["choices"][0]["message"].get("content") or ""
            out = re.sub(r"<think>.*?</think>", "", out, flags=re.DOTALL).strip()
            return out or None
        except Exception as exc:
            if extra:
                log(f"summary attempt failed ({exc}); retrying without chat_template_kwargs")
            else:
                log(f"summary failed: {exc}")
    return None
