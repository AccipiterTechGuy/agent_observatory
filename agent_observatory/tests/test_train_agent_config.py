"""The COMMITTED train/agent_config.json — codex catalog integrity + efforts_by_model schema.

ONE surface (the pane-probe decision, calibration/__init__ 2026-07-11): the committed file holds
what the operator's own codex PICKER offers — models AND account-gated reasoning tiers. That is the
surface a departure actually drives, so it is the only one worth asserting against.

Everything here is a PURE INTEGRITY CHECK on the shipped file: internal consistency, canonical
ordering, effort ceilings, favourites round-tripping. No external tools, no network, no CLI — so it
is hermetic and cannot rot when a vendor renames or delists a model.

Deliberately absent: any diff against a live vendor catalog. See the note above the favourites
section for why that check was removed on 2026-08-02.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

_CONFIG = Path(__file__).resolve().parent.parent / "train" / "agent_config.json"

# NO model snapshot (removed 2026-11-18). This file used to pin the codex model list and a per-model
# effort ceiling copied from one old calibration, so every correct RE-calibration failed it (a new
# gpt-6.2-sol, a delisted gpt-5.6-luna) and the "fix" was to copy the new list into the test — a
# test that only ever agreed with the last calibration proved nothing. What a calibration may store
# is checked by SHAPE below; whether the probe READS the picker right is proved against captured
# screens (tests/fixtures/calibration/, test_train_switch_calibration.py), which never change when
# the vendor ships a new model.
_EFFORT_CANON = ["low", "medium", "high", "xhigh", "max", "ultra"]
# A codex model slug as its picker and `/model <slug>` use it: lowercase, no spaces, dot/dash parts.
_SLUG_RE = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$")


@pytest.fixture(scope="module")
def codex_cfg():
    cfg = json.loads(_CONFIG.read_text(encoding="utf-8"))
    return cfg["agents"]["codex"]


def test_codex_models_are_a_well_formed_picker_list(codex_cfg):
    """Whatever the last calibration stored: a non-empty list of distinct model slugs — never a
    display name, a picker hint or a row tag that leaked out of the probe's parse."""
    models = codex_cfg["models"]
    assert isinstance(models, list) and models, "codex has no calibrated models"
    assert len(models) == len(set(models)), f"duplicate models: {models}"
    for m in models:
        assert isinstance(m, str) and _SLUG_RE.match(m), f"not a codex model slug: {m!r}"


def test_codex_excludes_hidden_catalog_entries(codex_cfg):
    assert "codex-auto-review" not in codex_cfg["models"]


def test_codex_efforts_are_known_tiers_in_canonical_order(codex_cfg):
    # Picker-probed tiers: non-empty, distinct, canonical order and never an invented value. Which
    # tiers a model offers is the account's (max/ultra are plan-gated), so no per-model ceiling.
    for slug, efs in codex_cfg["efforts_by_model"].items():
        assert efs, f"{slug}: empty effort list"
        assert len(efs) == len(set(efs)), f"{slug}: duplicate efforts {efs}"
        assert set(efs) <= set(_EFFORT_CANON), f"{slug}: unknown effort in {efs}"
        assert efs == [e for e in _EFFORT_CANON if e in set(efs)], f"{slug}: not canonical order"


def test_codex_flat_efforts_is_union_of_per_model(codex_cfg):
    union = []
    for slug in codex_cfg["models"]:
        for e in codex_cfg["efforts_by_model"][slug]:
            if e not in union:
                union.append(e)
    assert codex_cfg["efforts"] == union


def test_codex_efforts_by_model_keys_cover_models(codex_cfg):
    assert set(codex_cfg["efforts_by_model"]) == set(codex_cfg["models"])


def test_codex_every_per_model_effort_is_in_flat_union(codex_cfg):
    flat = set(codex_cfg["efforts"])
    for slug, efs in codex_cfg["efforts_by_model"].items():
        assert set(efs) <= flat, slug


def test_codex_setup_template_dropped_effort_line(codex_cfg):
    # codex has no `/effort` command — the picker sets effort. Only a single `/model` step.
    assert codex_cfg["setup_template"] == ["/model {model}"]


# There is deliberately NO live-catalog diff here. A `codex debug models` check lived at this spot
# until 2026-08-02; it asserted the committed file EQUALS the catalog command's model list, and it
# was wrong on the same two counts that retired the catalog command itself (calibration/__init__,
# 2026-07-11): it is a SECOND SOURCE OF TRUTH, and it does not exist off Linux.
#
# Concretely, it compared two surfaces that were never meant to agree. The committed file holds what
# the operator's own PANE-PROBED picker offers — what a departure actually drives. `codex debug
# models` reports `visibility` as a PER-ACCOUNT ENTITLEMENT: the same binary on the same host in the
# same minute lists gpt-5.4 + gpt-5.4-mini when authenticated and swaps them for gpt-5.2 when not,
# because those entries flip to `visibility: "hide"`. The test's gate checked that codex was
# INSTALLED, never that it was AUTHENTICATED, so an unauthenticated box failed on correct data and
# the documented remedy — regenerate agent_config.json — would have written the anonymous view over
# a correct catalog, dropping two usable models from the pickers and injecting one the account
# cannot run.
#
# Delisting cover is not lost: the PANE PROBE is the tripwire, it reads the surface the departure
# drives, and its hard rule is that a parse failure stores NOTHING rather than overwriting a good
# list. Assert parsers against captured fixtures (tests/fixtures/calibration/), never against a
# vendor's live catalog — model names are upstream's to change.


# ----------------------------------------------------------------- favourites (model shortlist)
def test_favorites_default_empty_means_the_whole_catalog(codex_cfg):
    """No stars = no shortlist. The pickers fall back to `models`, which is the DEFAULT and what
    every agent ships with — favourites only ever NARROW, and only when the operator asks."""
    assert codex_cfg.get("favorites", []) == [] or isinstance(codex_cfg.get("favorites"), list)


def test_write_agent_favorites_round_trips_and_survives_calibration(tmp_path, monkeypatch):
    """Stars are stored beside the probed catalog and a recalibration must NOT clear them.

    write_agent_calibration assigns only the fields it is handed, so `favorites` survives — which
    matters because a catalog is re-probed whenever a CLI ships models, and losing the shortlist
    every time would make it useless.
    """
    import json
    import train_store as tstore
    train = tmp_path / "train"
    train.mkdir()
    cfg = train / "agent_config.json"
    cfg.write_text(json.dumps({"agents": {"opencode": {"models": ["a", "b", "c"]}}}), encoding="utf-8")
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(train))

    out = tstore.write_agent_favorites("opencode", ["b", "c", "b", "auto", ""])
    stored = json.loads(cfg.read_text(encoding="utf-8"))["agents"]["opencode"]
    assert stored["favorites"] == ["b", "c"]              # deduped, `auto`/blank scrubbed
    assert out["agents"]["opencode"]["favorites"] == ["b", "c"]

    tstore.write_agent_calibration("opencode", models=["a", "b", "c", "d"], calibrated_at="now")
    stored = json.loads(cfg.read_text(encoding="utf-8"))["agents"]["opencode"]
    assert stored["models"] == ["a", "b", "c", "d"]
    assert stored["favorites"] == ["b", "c"], "a recalibration must not clear the shortlist"


def test_write_agent_favorites_rejects_an_unknown_agent(tmp_path, monkeypatch):
    import train_store as tstore
    with pytest.raises(tstore.InvalidField):
        tstore.write_agent_favorites("not-an-agent", ["x"])
