"""The departure pre-flights against the REAL claude and codex CLIs — on a scratch ptyd, never the
live daemon. DESELECTED by default: it boots the operator's real CLIs (no prompt is sent, no model
is called, each scratch pane is closed by its own id). Run it deliberately:

    POPUP_GUARD_LIVE_CLIS=1 python -m pytest -n 0 tests/test_popup_guard_live_clis.py -s

What it proves: through the real pre-flight → ``LiveTransport`` → ``observatory.actions`` → an
in-process ptyd (``config.PTYD_BASE`` pinned to a dead address), each CLI boots in calibration's
stable scratch folder, any catalogued pop-up on the way is answered, and a clean prompt passes.
It also checks the two settings files the incident was about are byte-identical afterwards and
that the drift alarm saw nothing.

What it does NOT do: make a pop-up appear. The only way to make claude show its trust menu or its
fullscreen upsell again would be to change ``~/.claude`` (or trust a fresh folder, which writes the
operator's ``~/.claude.json`` / ``~/.codex/config.toml``) — the card forbids that, so those
answers are proven by the recorded incident bytes and the fake CLI (``test_popup_guard*.py``).
"""
from __future__ import annotations

import hashlib
import os

import pytest

from test_popup_guard_real_ptyd import real_ptyd  # noqa: F401 — the in-process ptyd fixture

pytestmark = pytest.mark.skipif(os.environ.get("POPUP_GUARD_LIVE_CLIS") != "1",
                                reason="boots the real claude/codex CLIs — run deliberately "
                                       "with POPUP_GUARD_LIVE_CLIS=1")

_WATCHED = ("~/.claude/settings.json", "~/.codex/config.toml")


def _digests() -> dict:
    out = {}
    for p in _WATCHED:
        full = os.path.expanduser(p)
        try:
            with open(full, "rb") as fh:
                out[p] = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            out[p] = None
    return out


@pytest.fixture
def quiet_spawn(monkeypatch):
    """The real spawn path, minus the two side effects that belong to the LIVE observatory: the
    provider-session registry write and the Codex service auto-repair."""
    from observatory import actions
    monkeypatch.setattr(actions, "_provider_spawn_plan", lambda *a, **k: None)
    monkeypatch.setattr(actions, "_record_provider_spawn", lambda *a, **k: None)
    monkeypatch.setattr(actions.codex_service, "heal_if_stuck", lambda *a, **k: None)


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_the_real_cli_passes_its_preflight_on_a_scratch_ptyd(real_ptyd, quiet_spawn, runtime):  # noqa: F811
    from conveyor_engine import panes, preflight, settings_drift
    from observatory import ptyd_client

    before, snap = _digests(), settings_drift.take([runtime])
    result = preflight._PREFLIGHTS[runtime](panes.LiveTransport())
    print(f"\n[{runtime}] {result.line()}\n[{runtime}] checks: {result.checks}\n"
          f"[{runtime}] last screen (tail):\n" + "\n".join(result.screen.splitlines()[-12:]))
    assert result.ok, result.line()
    assert result.checks, "the pre-flight recorded what it saw"
    assert ptyd_client.list_sessions() == [], "the scratch pane was not closed"
    assert _digests() == before, "a settings file changed during the pre-flight"
    drift = settings_drift.drift_lines(snap, settings_drift.take([runtime]),
                                       stage="the live pre-flight")
    print(f"[{runtime}] drift: {drift or 'none'}")
    assert drift == []
