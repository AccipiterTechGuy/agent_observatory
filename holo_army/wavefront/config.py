"""Env-driven settings for the harness. Everything points at the LOCAL model only."""
from __future__ import annotations

import os
import re


def _env(name: str, default):
    v = os.environ.get(name)
    return v if v not in (None, "") else default


# The local OpenAI-compatible endpoint (llama-server). NEVER an Anthropic URL.
MODEL_BASE_URL = _env("WAVEFRONT_MODEL_BASE_URL", "http://127.0.0.1:8090/v1")
# None -> resolve from GET /v1/models at first use (the loaded GGUF id).
MODEL_NAME = _env("WAVEFRONT_MODEL", None)
# Local servers ignore the key; we still must send something non-empty.
MODEL_API_KEY = _env("WAVEFRONT_MODEL_API_KEY", "local")

# --- model fitness for crew / build work -----------------------------------------------------
# NOTE: a ~4B model (e.g. gemma-4B) is NOT fit for this system — it emits unusable code and
# rubber-stamps audits. So BUILD-QUALITY tests (end-to-end "make it work", snake) and real crew
# work need a capable model (a qwen-32B-class id is the proven bar). Harness-MECHANICS tests
# still run on a small model ON PURPOSE — they assert the tool-call ROUTE, not code quality —
# so this gate is opt-in (use the `require_fit_model` fixture / `model_fit_for_crew`), NOT a
# blanket skip. Override the gate with WAVEFRONT_ASSUME_MODEL_FIT=1.
# The regex flags a served id whose size token is <=4B ("…-4b") but NOT "…-32b" (the digit before
# 'b' must not be preceded by another digit, so the "2b" in "32b" never matches) and NOT an MoE
# ACTIVE-param suffix "…-a3b" (preceding 'a' is excluded — e.g. "qwen3-35b-a3b" is a fit 35B model).
_UNFIT_SIZE_RE = re.compile(r"(?<![\d.a])([0-4](?:\.\d)?)\s*b\b", re.I)


def model_fit_for_crew(model_name) -> bool:
    """False when the served model id looks too small (<=4B) to do real build work; True otherwise.
    Honours WAVEFRONT_ASSUME_MODEL_FIT=1 as an explicit override."""
    if _env("WAVEFRONT_ASSUME_MODEL_FIT", "") == "1":
        return True
    return _UNFIT_SIZE_RE.search(model_name or "") is None

# At startup wavefront probes the endpoint to resolve the model id; with none it exits. But the
# endpoint can lag the process briefly — a crew spawns the soldier and its model bridge in the
# same breath, so the socket may not accept connections for tens of ms. probe() is single-shot,
# so we retry it for up to this many seconds before deciding the model is truly absent. This is
# what kept the 2nd jailed soldier (the auditor) from dying on launch. 0 disables the wait.
MODEL_WAIT_S = float(_env("WAVEFRONT_MODEL_WAIT_S", "15"))

REQUEST_TIMEOUT = float(_env("WAVEFRONT_REQUEST_TIMEOUT", "120"))
# Transient-transport retries (connect/timeout/429/5xx) — the local server is shared, so it can
# briefly refuse under burst load from multiple soldiers; the SDK backs off and retries.
MAX_RETRIES = int(_env("WAVEFRONT_MAX_RETRIES", "4"))
TEMPERATURE = float(_env("WAVEFRONT_TEMPERATURE", "0.2"))
MAX_TOKENS = int(_env("WAVEFRONT_MAX_TOKENS", "0")) or None

# Where durable session transcripts live (sessions/<id>/transcript.jsonl).
SESSIONS_ROOT = _env("WAVEFRONT_SESSIONS_ROOT", "sessions")
