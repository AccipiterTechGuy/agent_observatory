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
     r"(?:visit|open)\s+https?://\S+\s+.*(?:authenticate|log[ -]?in)|"
     # a device-code sign-in waiting on the browser (grok, live 2026-12-18: "Approve in your
     # browser to finish signing in. <code>") -- the flow's shape, not one CLI's sentence
     # Both forms need a sign-in word, so "confirm in the browser preview" is not one.
     r"(?:approve|authori[sz]e|confirm)\s+(?:it\s+|this\s+(?:device\s+)?)?in\s+(?:your|the)\s+"
     r"browser\b[^\n]{0,40}?\b(?:sign(?:ing)?|log(?:ging)?)[ -]?in\b|"
     r"\bto\s+(?:finish|complete)\s+(?:signing|logging)\s+in\b"),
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
    # The probe puts the operator's local-router aliases FIRST (calibration/hermes_local.py: read
    # from the config file, not the screen) and records exactly which in ``local_aliases``. Those
    # and nothing else may come before the picker's own rows (live 2026-12-18: four aliases made
    # every complete walk look partial, so the passive update banner refused the store).
    local = observed.get("local_aliases") or []
    if not isinstance(local, list) or not all(isinstance(a, str) and a for a in local):
        return False
    return result.models == _dedupe([*local, *(m for p in providers for m in details[p["name"]])])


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


_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
#: a device-flow one-time code (``ABCD-EFGH``) -- masked in the evidence a sign-in screen leaves
_DEVICE_CODE_RE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4}\b")


def _short(line: str, limit: int = 100) -> str:
    line = _EMAIL_RE.sub("[email]", " ".join(line.split()))
    return line if len(line) <= limit else line[:limit - 1] + "…"


def screen_ends(screen: str) -> str:
    """``'Hooks' … 't trust all · enter review · esc close'``: the TOP and BOTTOM line of the frame
    drawn last. A full-screen dialog is drawn on a cleared screen, so its top is the first line
    after the last run of 3+ blank rows (else the first non-blank line). Bounded, e-mail masked;
    ``""`` for an empty screen."""
    lines = _strip_ansi(screen or "").splitlines()
    filled = [i for i, ln in enumerate(lines) if ln.strip()]
    if not filled:
        return ""
    top, blank = filled[0], 0
    for i, ln in enumerate(lines):
        if ln.strip():
            if blank >= 3:
                top = i
            blank = 0
        else:
            blank += 1
    first, last = _short(lines[top]), _short(lines[filled[-1]])
    return f"'{first}'" if top == filled[-1] else f"'{first}' … '{last}'"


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
        self.last_screen = ""            # the last frame the probe read (what it failed on)

    def __getattr__(self, name):
        return getattr(self.transport, name)

    def read_tail(self, handle, lines=40):  # TRAIN-MODULE: degraded-frame gate
        screen = self.transport.read_tail(handle, lines=lines)
        self.last_screen = screen
        if self.agent == "hermes":
            self.passive_notices = _dedupe(self.passive_notices + _passive_notices(screen))
        reason = degraded_reason(screen, defer_passive_updates=self.agent == "hermes")
        if reason:
            raise DegradedScreen(reason, screen)
        return screen

    def explain_failure(self, handle, result):  # TRAIN-MODULE: name what a failed probe saw
        """A probe that FAILED (any agent, any step): say what the pane showed instead of only
        "header not found". Reads only -- presses nothing, trusts nothing, stores nothing.

        1. The WHOLE screen goes through the degraded-screen check. A probe reads the pane's
           bottom rows, and a tall pane can hold its sign-in prompt above them (grok, live
           2026-12-18: the probe saw 60 blank rows and "ctrl+q quit"; "Approve in your browser
           to finish signing in" sat higher up). A match becomes the error.
        2. Otherwise the error names the frame the probe failed on: its top line and its bottom
           line (codex, live 2026-12-18: a "Hooks … 1 hook needs review" dialog covered the
           picker, and the error said only that the picker header was missing).
        """
        if result.ok:
            return result
        try:
            whole = self.transport.read_tail(handle, lines=None) or ""
        except Exception:  # noqa: BLE001 — an unreadable pane: keep the probe's own error
            whole = ""
        reason = degraded_reason(whole, defer_passive_updates=self.agent == "hermes")
        if reason:
            shown = "\n".join(_EMAIL_RE.sub("[email]", _DEVICE_CODE_RE.sub("[code]", ln.rstrip()))
                              for ln in _strip_ansi(whole).splitlines() if ln.strip())
            result.error = f"{reason} (whole screen read after the probe failed: {result.error})"
            result.evidence = _clip_evidence("== whole screen after the failure ==\n"
                                             + shown[-2000:] + "\n\n" + (result.evidence or ""))
            return result
        ends = screen_ends(self.last_screen)
        if ends:
            result.error = f"{result.error}; the screen it failed on showed {ends}"
        return result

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
