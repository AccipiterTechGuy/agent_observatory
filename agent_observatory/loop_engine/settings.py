"""Read-only view of the durable ``loop_engine`` settings block → a normalized :class:`EngineConfig`.

The block itself lives in ``operator_settings`` (the CAS-under-lock writer is there); this module only
READS a snapshot and coerces it. ``config_from_dict`` is pure (unit-tested); ``load_config`` is the
thin impure reader that lazy-imports operator_settings so the pure core never depends on it.
"""
from __future__ import annotations

import logging
import re

from .models import EngineConfig

log = logging.getLogger(__name__)

DEFAULT_ALLOWED_WORDS = ("continue", "proceed", "resume", "keep going", "go ahead", "carry on")
# A word may contain ONLY letters/digits/underscore/space (1-32). This is a HARD boundary here too
# (not only in operator_settings) so an EngineConfig built from ANY source can never carry a word with
# shell metacharacters / an injected instruction.
_SAFE_WORD_RE = re.compile(r"^[\w ]{1,32}$")


def config_from_dict(d: dict) -> EngineConfig:
    """Normalize a raw ``loop_engine`` mapping into an EngineConfig (defensive: any missing/odd field
    falls back to a SAFE default — disabled, continue, no enrollments)."""
    d = d or {}
    allowed = d.get("allowed_words") or list(DEFAULT_ALLOWED_WORDS)
    allowed = [str(w).strip() for w in allowed
               if isinstance(w, str) and _SAFE_WORD_RE.fullmatch(str(w).strip())]
    if "continue" not in allowed:                 # never orphan the default
        allowed.insert(0, "continue")
    word = str(d.get("continue_word") or "continue")
    if word not in allowed:                        # off-list word can never be sent
        log.warning("loop_engine: continue_word %r not in allowed_words — falling back to 'continue'", word)
        word = "continue"
    return EngineConfig(
        enabled=bool(d.get("enabled", False)),
        auto_enroll=bool(d.get("auto_enroll", False)),
        auto_enroll_owned=bool(d.get("auto_enroll_owned", False)),
        continue_word=word,
        allowed_words=tuple(allowed),
        enrolled_panes=frozenset(str(p) for p in (d.get("enrolled_panes") or [])),
        excluded_panes=frozenset(str(p) for p in (d.get("excluded_panes") or [])),
        dry_run=bool(d.get("dry_run", True)),   # SAFE default: observe-only unless explicitly armed
    )


def load_config() -> EngineConfig:
    """Current EngineConfig from operator_settings (disabled defaults if the block is absent)."""
    try:
        from operator_settings import store as opstore  # lazy: pure core must not import this
        block = opstore.effective_loop_engine()
    except Exception as exc:  # noqa: BLE001
        log.warning("loop_engine: cannot read settings (%s) — engine treated as OFF", exc)
        block = None
    return config_from_dict(block or {})
