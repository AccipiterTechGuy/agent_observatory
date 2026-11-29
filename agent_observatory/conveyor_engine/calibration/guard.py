"""Refuse degraded scratch screens before a parser can report success.

Check every frame, before evidence clipping: a warning lost to the 8K display
limit must still refuse the write. Catalog prose (token budgets, model names)
is not an error screen; match actionable messages, not bare keywords.
"""
from __future__ import annotations

import re

from .parsers import _dedupe, _strip_ansi
from .result import _clip_evidence


_DEGRADED = (
    ("login/OAuth", r"requires?\s+log[ -]?in|not\s+logged\s+in|logged\s+out|"
     r"(?:please|must|need to)\s+(?:log[ -]?in|sign[ -]?in)|"
     r"(?:log[ -]?in|sign[ -]?in|authentication)\s+(?:required|failed)|"
     r"(?:run|use)\s+/login\b|log[ -]?in\s+to\s+(?:continue|use)|"
     r"(?:OAuth|authentication)\s+(?:error|expired)|"
     r"(?:invalid|missing|expired)\s+(?:API\s+key|credentials?|access\s+token)|"
     r"(?:visit|open)\s+https?://\S+\s+.*(?:authenticate|log[ -]?in)"),
    ("quota/limit", r"(?:quota|usage\s+limit|rate\s+limit|message\s+limit|credit\s+balance)"
     r"[^\n]{0,60}(?:exceeded|exhausted|reached|depleted)|"
     r"(?:exceeded|exhausted|reached|hit)\s+(?:your\s+|the\s+)?"
     r"(?:quota|usage\s+limit|rate\s+limit|limit)|"
     r"rate[ -]limited|too\s+many\s+requests|out\s+of\s+(?:credits|quota)|"
     r"insufficient\s+(?:credits|balance)|limit\s+reached"),
    ("update", r"(?:update|upgrade)\s+(?:available|required|needed)|"
     r"new\s+(?:version|update)\s+available|please\s+(?:update|upgrade)|"
     r"\b\d+\s+commits?\s+behind\b"),
    ("error", r"^\s*[│┃!⚠❌✗]*\s*(?:error|fatal|exception|traceback)\b(?:\s*[:(]|\s*$)|"
     r"^\s*[│┃!⚠❌✗]*\s*error\s+(?:connecting|loading|fetching|starting)\b|"
     r"\b(?:HTTP\s+(?:401|403|429|5\d\d)|unauthorized|authentication\s+failed)\b"),
)

# This is the observed informational Hermes banner, not an update dialog.
# Defer its decision until the provider walk proves the normal catalog complete.
# Required/available update dialogs elsewhere in the frame still refuse.
# Hermes 0.22.2 (live 2026-11-19) draws the same banner as a bare "⚠ update available" line in
# its welcome box -- the whole line, nothing else on it.
_PASSIVE_HERMES_UPDATE = re.compile(
    r"^\s*[│┃]?\s*(?:⚠?\s*\d+\s+commits?\s+behind\s*[—-]\s*"
    r"run\s+hermes\s+update(?:\s+to\s+update)?|⚠\s*update\s+available)\s*[│┃]?\s*$", re.I)


def _passive_notices(screen: str) -> list[str]:
    return [line.strip() for line in _strip_ansi(screen).splitlines()
            if _PASSIVE_HERMES_UPDATE.fullmatch(line)]


def _hermes_surface_complete(result) -> bool:
    """Hermes has no effort axis; require its entire non-empty provider catalog.

    The probe builds this provenance only after reading and checking every
    provider's own declared count. A banner alone or partial walk cannot qualify.
    """
    if result.agent != "hermes" or not result.ok or not result.models:
        return False
    observed = result.observed or {}
    if observed.get("kind") != "provider_model_picker":
        return False
    providers = observed.get("providers") or []
    details = observed.get("models_by_provider") or {}
    if not providers or set(details) != {p["name"] for p in providers}:
        return False
    if any(not details[p["name"]] or len(details[p["name"]]) != p["count"] for p in providers):
        return False
    return result.models == _dedupe(m for p in providers for m in details[p["name"]])


def degraded_reason(screen: str, *, defer_passive_updates: bool = False) -> str:
    text = _strip_ansi(screen)
    if defer_passive_updates:
        # Classify the matched line separately; the original evidence is kept.
        text = "\n".join(line for line in text.splitlines()
                         if not _PASSIVE_HERMES_UPDATE.fullmatch(line))
    for category, pattern in _DEGRADED:
        m = re.search(pattern, text, re.I | re.M)
        if m:
            return f"degraded {category} screen: {m.group(0).strip()}"
    return ""


class DegradedScreen(RuntimeError):
    def __init__(self, reason, screen):
        super().__init__(reason)
        self.screen = _clip_evidence(screen)


class GuardedTransport:
    """Delegate pane operations; guard each screen the existing probes read."""

    def __init__(self, transport, agent: str):
        self.transport = transport
        self.agent = agent
        self.passive_notices: list[str] = []

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def read_tail(self, handle, lines=40):  # TRAIN-MODULE: degraded-frame gate
        screen = self.transport.read_tail(handle, lines=lines)
        if self.agent == "hermes":
            self.passive_notices = _dedupe(self.passive_notices + _passive_notices(screen))
        reason = degraded_reason(screen, defer_passive_updates=self.agent == "hermes")
        if reason:
            raise DegradedScreen(reason, screen)
        return screen

    def finish(self, result):
        if self.passive_notices:
            complete = _hermes_surface_complete(result)
            # Preserve the actual notice in API evidence even if startup chrome
            # would otherwise push it beyond the existing evidence display cap.
            result.evidence = _clip_evidence("== passive startup update notice ==\n"
                                              + "\n".join(self.passive_notices)
                                              + "\n\n" + result.evidence)
            if not complete:
                result.error = ("degraded update screen: passive notice without a fully read normal picker"
                                + (f"; {result.error}" if result.error else ""))
        return result


def result_refusal(result, previous: dict) -> str:
    reason = degraded_reason(result.evidence, defer_passive_updates=_hermes_surface_complete(result))
    if reason:
        return reason
    for field in ("models", "efforts"):
        if getattr(result, field) == [] and previous.get(field):
            return f"wholesale loss of {field}: refusing an empty replacement of the stored non-empty list"
    return ""
