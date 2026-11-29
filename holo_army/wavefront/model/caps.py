"""Load-time capability probe: does the served model have a NATIVE tool-call parser?

If yes, the loop may use OpenAI JSON tool-calls for shallow tools; if no, it routes ALL actions
through the TEXT SEARCH/REPLACE floor (02_local_model_toolcalling.md §4). We consult llama-server's
`/props` (authoritative for this build, already cached by the Lab's server_ctl) and fall back to a
model-family table when the server doesn't expose a capability flag.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from .. import config

# Families with a first-class llama.cpp tool-call parser (02 §1). DeepSeek etc. -> TEXT floor.
_NATIVE = {"qwen", "qwen2", "qwen3", "llama", "llama3", "hermes", "mistral",
           "devstral", "functionary", "firefunction", "command-r", "glm"}


@dataclass
class Caps:
    model: str | None
    family: str
    native_tools: bool
    source: str  # "props" | "family"
    raw_props: dict = field(default_factory=dict)


def _root(base_url: str) -> str:
    b = base_url.rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def _family(model_id: str) -> str:
    m = (model_id or "").lower()
    for fam in ("qwen3", "qwen2", "qwen", "deepseek", "llama3", "llama", "hermes",
                "devstral", "mistral", "glm", "gemma", "phi", "command-r",
                "functionary", "firefunction"):
        if fam in m:
            return fam
    return "unknown"


def _native_from_props(props: dict):
    caps = props.get("chat_template_caps")
    if isinstance(caps, bool):
        return caps
    if isinstance(caps, dict):
        for k in ("tools", "supports_tools", "tool_use", "tool_calls"):
            if k in caps:
                return bool(caps[k])
    return None


def probe(base_url: str | None = None, timeout: float = 5.0) -> Caps:
    base = base_url or config.MODEL_BASE_URL
    root = _root(base)
    props: dict = {}
    model_id: str | None = None
    try:
        with httpx.Client(timeout=timeout) as c:
            rp = c.get(f"{root}/props")
            if rp.status_code == 200:
                props = rp.json()
            rm = c.get(f"{base.rstrip('/')}/models")
            if rm.status_code == 200:
                data = rm.json().get("data") or []
                if data:
                    model_id = data[0].get("id")
    except httpx.HTTPError:
        pass

    fam = _family(model_id or props.get("model_path", ""))
    native = _native_from_props(props)
    if native is None:
        base_fam = fam.split("-")[0].rstrip("0123456789.")
        native = (fam in _NATIVE) or (base_fam in _NATIVE)
        source = "family"
    else:
        source = "props"
    return Caps(model=model_id, family=fam, native_tools=bool(native), source=source, raw_props=props)
