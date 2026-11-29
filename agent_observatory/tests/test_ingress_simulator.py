"""The both-doors ingress simulation, run inside the suite so it cannot rot.

``scripts/simulate_ingress_both_sides.py`` drives every runtime's REAL parser, the REAL
``POST /api/pane/{addr}/send`` handler, the REAL ledger consumer and the REAL archive
sweep into the REAL three stores, and grades fifteen properties per CLI (see its
docstring) — with the legacy screen-derived user lane armed at the production
configuration, so its defences are load-bearing here exactly where production makes them
load-bearing (a sabotage of them fails the armed CLIs). A committed proof script that
only ever runs by hand goes stale silently — the exact failure mode
``docs/…/verify-scripts-not-in-pytest`` exists to warn about — so the suite runs the same engine.

It earns its place: on the run that introduced it, it caught three defects nothing else did —
opencode promoting an UNSENT composer draft to a user turn, antigravity's text-keyed repaint
windows producing a false ordinal anchor that re-appended a turn the store already held, and
hermes storing one streamed reply as a chain of growing prefix sections.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parents[1]
_SCRIPT = _PKG / "scripts" / "simulate_ingress_both_sides.py"


@pytest.fixture(scope="module")
def sim():
    """Import the harness as a module (it is a script, not a package member)."""
    if str(_PKG) not in sys.path:
        sys.path.insert(0, str(_PKG))
    spec = importlib.util.spec_from_file_location("simulate_ingress_both_sides", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod        # register BEFORE exec: @dataclass resolves through it
    spec.loader.exec_module(mod)
    return mod


def _kinds():
    spec = importlib.util.spec_from_file_location("_sim_kinds", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    if str(_PKG) not in sys.path:
        sys.path.insert(0, str(_PKG))
    spec.loader.exec_module(mod)
    return sorted(mod.PROFILES)


@pytest.mark.parametrize("kind", _kinds())
def test_both_ingress_doors_hold_for_every_cli(kind, sim, tmp_path, monkeypatch):
    """Per CLI: composer + terminal turns each recorded once with the right source, refused
    sends and unsent drafts recorded nowhere, one streamed reply stored/rendered once, the
    conversation free of tool/code rows while both sibling stores receive theirs, and an
    unchanged re-sweep changing not one byte."""
    # The simulator points config at its own scratch root; the suite's session-wide store
    # redirect (tests/conftest.py) still stands underneath, so nothing can reach pane_logs/.
    result = sim.run_one(kind, tmp_path / kind)
    failures = [f"{name}: {detail}" for name, ok, detail in result.checks if not ok]
    assert not failures, f"{kind} failed {len(failures)}/{len(result.checks)}:\n  " + \
        "\n  ".join(failures)


def test_every_supported_cli_is_covered(sim):
    """The card names eight CLIs; the simulator must cover all of them (plus wavefront, our own
    soldier). A runtime that quietly drops out of PROFILES would take its proof with it."""
    assert set(sim.PROFILES) >= {"claude", "codex", "opencode", "antigravity",
                                 "hermes", "grok", "kimi", "qwen"}


def test_profiles_declare_their_streaming_contract(sim):
    """Every profile says which streaming contract its runtime is under, and the value matches
    the store's own dispatch table — so flipping a CLI's STORES row without revisiting its proof
    fails here instead of silently changing what the simulator asserts."""
    from chat_history import store as chat_store
    for kind, profile in sim.PROFILES.items():
        has_row = kind in chat_store.STORES
        want = "collapse" if has_row else "fold_at_read"
        assert profile.stream_store == want, (
            f"{kind}: STORES row={has_row} but profile declares {profile.stream_store!r}")
