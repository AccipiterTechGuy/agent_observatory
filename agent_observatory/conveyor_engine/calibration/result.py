"""calibration/result.py — the CALIBRATION RESULT type + its deny-by-default secret scrubber.

Split out of the single-file ``calibration.py`` (2026-07-18) so the module name answers "where is
the result/redaction contract handled?". PURE: no pane, no transport, no store — it is the type the
probes fill in and the orchestrator writes from, plus the two timestamp/evidence helpers that shape
what a result carries back.

Everything a probe carries back is returned by ``POST /api/train/calibrate/{agent}`` in ONE payload
and the sources we read hold LIVE API KEYS, so the scrub is applied to the RESULT TYPE — deny by
default, catalog fields exempt because a redaction would CORRUPT an identifier. The reasoning that
earned each of those rules is kept verbatim on the constants and on
:class:`CalibrationResult` below.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

_EVIDENCE_MAX_CHARS = 8000       # cap the raw capture we carry back (a screen, never a transcript)


#: A credential-shaped token (``sk-…`` and friends) and a ``key/token/secret: <value>`` assignment.
#: Everything a probe carries back — ``evidence`` (a CLI's own config file or screen), ``error`` (its
#: STDERR), ``note``, ``observed`` — is returned by ``POST /api/train/calibrate/{agent}`` in ONE
#: payload, and the sources we read hold LIVE API KEYS (``~/.qwen/settings.json``'s ``env`` block,
#: ``~/.grok/config.toml``, a 401 stderr echoing ``Authorization: Bearer …``). So the scrub is applied
#: to the RESULT TYPE, not to the fields we happened to think of: see ``CalibrationResult.__setattr__``.
_SECRET_TOKEN_RE = re.compile(r"\b(?:sk|pk|ghp|gho|xox[bpsa])[-_][A-Za-z0-9_\-]{6,}")
#: ``Authorization: Bearer <token>`` — the shape a 401 stderr echoes back. Kept SEPARATE from the
#: assignment rule so that one can demand a real ``:``/``=`` separator: without it, a keyword in
#: prose ("the token-burning chat prompt") would be mangled into a redaction.
_BEARER_RE = re.compile(r"(\bBearer\s+)(\S{6,})", re.I)
_SECRET_ASSIGN_RE = re.compile(
    r"(\"?[A-Za-z0-9_\-]*(?:api[_-]?key|token|secret|password|credential|authorization)\"?"
    r"\s*[:=]\s*\"?)([^\"'\s,}]{6,})",
    re.I)
_REDACTED = "[redacted]"


def _redact_secrets(text: str) -> str:
    text = _SECRET_TOKEN_RE.sub(_REDACTED, str(text or ""))
    text = _BEARER_RE.sub(lambda m: m.group(1) + _REDACTED, text)
    return _SECRET_ASSIGN_RE.sub(lambda m: m.group(1) + _REDACTED, text)


def _scrub_secrets(value):
    """Recursively redact every string inside ``value`` — dict KEYS included.

    Keys matter: ``observed`` maps ids → display names, and a key is just as visible in the API
    payload as a value (auditor, 2026-07-11 — the old whole-type guard scrubbed values only).
    """
    if isinstance(value, str):
        return _redact_secrets(value)
    if isinstance(value, list):
        return [_scrub_secrets(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_scrub_secrets(v) for v in value)
    if isinstance(value, dict):
        return {_scrub_secrets(k): _scrub_secrets(v) for k, v in value.items()}
    return value


#: The CATALOG fields — the only fields the scrubber may NOT touch. Everything else on a result is
#: scrubbed: DENY BY DEFAULT, so a display field added tomorrow is covered the day it is added rather
#: than shipping unscrubbed until someone remembers to list it (the leak already came back twice by
#: exactly that route). The exemption is what needs a deliberate decision, not the protection.
#:
#: These four are exempt because they are IDENTIFIERS, and a redaction pattern bites plausible ones:
#: ``sk-telecom/model-v1`` → ``[redacted]/model-v1``, ``provider/token:transformer-v1`` →
#: ``provider/token:[redacted]`` (auditor, 2026-07-11). A catalog silently CORRUPTED by our own
#: security fix, stamped a success, is the exact lie class this whole module exists to kill. A model
#: with "token" in its name is not exotic, so the rule is structural, not a better regex. They are also
#: the fields that never carry a secret: they are lists of slugs we PARSED, not text a CLI handed us.
_CATALOG_FIELDS = frozenset({"models", "efforts", "efforts_by_model", "setup_template"})

#: Never scrubbed, never a secret, and would be destroyed by it: the agent name, the ISO timestamp,
#: and the stored flag. (``agent`` is a key we chose; a ``[redacted]`` timestamp would be a bug.)
_PLAIN_FIELDS = frozenset({"agent", "calibrated_at", "stored"})


@dataclass
class CalibrationResult:
    """One agent's calibration outcome — what to store, plus evidence and any error.

    ``models``/``efforts``/``efforts_by_model``/``observed``/``setup_template`` are the fields
    to WRITE (``None`` = leave that field untouched — the stale-list guard). ``error`` is set iff
    the probe/parse failed (then NOTHING is written). ``evidence`` is always the raw capture (the
    picker screen or the JSON) so a human can see exactly what the CLI showed.

    NO FIELD CAN HOLD A CREDENTIAL, and NO CATALOG FIELD IS EVER REWRITTEN. The scrubber is DENY BY
    DEFAULT: it runs over every field except the declared exemptions — :data:`_CATALOG_FIELDS` (the
    identifiers, which a redaction would CORRUPT: a corrupted catalog under a success stamp is the same
    lie as a stale one) and :data:`_PLAIN_FIELDS`. So a display field added tomorrow is guarded the day
    it is added, rather than shipping unscrubbed until someone remembers to list it — which is how the
    leak came back twice.

    It scrubs at assignment (so a direct ``result.error`` read from a log or the board is safe, strings
    being immutable) AND again in :meth:`to_dict`, which is what the API serializes — so a dict/list
    MUTATED after assignment cannot smuggle a secret past the first pass.
    """
    agent: str
    models: Optional[list] = None
    efforts: Optional[list] = None
    efforts_by_model: Optional[dict] = None
    observed: Optional[dict] = None
    setup_template: Optional[list] = None
    evidence: str = ""
    error: str = ""
    note: str = ""
    calibrated_at: str = ""
    stored: bool = False

    def __setattr__(self, name, value):
        """Scrub EVERY field at assignment except the catalog — deny by default.

        Assignment-time (not just serialization-time) because ``error`` is read DIRECTLY too — by
        logs and the board — and a to_dict-only guard would leak there. The catalog is exempt because
        redacting an identifier CORRUPTS it; see :data:`_CATALOG_FIELDS`. A field that is neither
        catalog nor plain — anything added later — is scrubbed, because that is the safe default.
        """
        exempt = name in _CATALOG_FIELDS or name in _PLAIN_FIELDS
        object.__setattr__(self, name, value if exempt else _scrub_secrets(value))

    @property
    def ok(self) -> bool:
        return not self.error

    def scrubbed_observed(self) -> Optional[dict]:
        """``observed`` as it may be PERSISTED/SERIALIZED — re-scrubbed, since a dict can be mutated
        after assignment (the assignment-time pass only saw the object it was handed)."""
        return _scrub_secrets(self.observed) if self.observed is not None else None

    def to_dict(self) -> dict:
        """The API payload — re-scrubbed at the serialization boundary, deny by default.

        Assignment-time scrubbing already cleaned these, but a dict/list field can be MUTATED
        afterwards (``observed["late"] = <a secret>``), and that mutation never passes through
        ``__setattr__``. So every non-catalog field is scrubbed AGAIN here, on the way out. Both
        passes read the same two exemption sets, so there is exactly one place to reason about.
        """
        payload = {
            "agent": self.agent,
            "ok": self.ok,
            "models": self.models,
            "efforts": self.efforts,
            "efforts_by_model": self.efforts_by_model,
            "observed": self.observed,
            "setup_template": self.setup_template,
            "evidence": self.evidence,
            "error": self.error,
            "note": self.note,
            "calibrated_at": self.calibrated_at,
            "stored": self.stored,
        }
        return {k: (v if k in _CATALOG_FIELDS or k in _PLAIN_FIELDS or k == "ok" else _scrub_secrets(v))
                for k, v in payload.items()}
def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _clip_evidence(text: str) -> str:
    text = _redact_secrets(text)
    return text if len(text) <= _EVIDENCE_MAX_CHARS else text[:_EVIDENCE_MAX_CHARS] + "\n…[truncated]"
