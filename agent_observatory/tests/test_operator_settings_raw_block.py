"""B3 — the PUBLIC raw-block seam in ``operator_settings.store`` and the corrupt-YAML fix.

Blocks the normalizer does not own (``crew_train``) live in the same settings file. They
used to be read/written by reaching into ``store._SETTINGS_LOCK`` + ``store._atomic_write``
from :mod:`conveyor_engine.settings`; the supported door is now
:func:`operator_settings.store.read_raw_block` / :func:`~operator_settings.store.update_raw_block`.

The FIX under test: a save against a CORRUPT settings file used to start from an empty
document, so the operator's whole settings file was replaced by just the block being
saved. It now raises :class:`operator_settings.store.SettingsFileCorrupt` and leaves the
file byte-identical. Reads stay fail-safe (corrupt ⇒ ``{}`` ⇒ the caller's OFF default).
"""
from __future__ import annotations

import importlib

import pytest
import yaml

from conveyor_engine import settings


@pytest.fixture
def yaml_path(tmp_path, monkeypatch):
    path = tmp_path / "operator_settings.yaml"
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    for k in ("OBSERVATORY_TRAIN_MERGE_ON_PASS", "OBSERVATORY_TRAIN_PUSH_ON_MERGE",
              "OBSERVATORY_TRAIN_SUPERVISOR_MERGES", "OBSERVATORY_TRAIN_AUTOFEED",
              "OBSERVATORY_TRAIN_AUTOCLOSE_PANES", "OBSERVATORY_TRAIN_AUTOCLOSE_DELAY_MIN"):
        monkeypatch.delenv(k, raising=False)
    import operator_settings.store as op_store
    importlib.reload(op_store)
    return path


@pytest.fixture
def store(yaml_path):
    import operator_settings.store as op_store
    return op_store


CORRUPT = "crew_train: {autofeed: true\nloop_engine: [unclosed\n  : : :\n"


# ================================================================ read_raw_block
def test_read_raw_block_missing_file_is_empty(store):
    assert store.read_raw_block("crew_train") == {}


def test_read_raw_block_returns_the_block(store, yaml_path):
    yaml_path.write_text(yaml.safe_dump({"crew_train": {"autofeed": True}}), encoding="utf-8")
    assert store.read_raw_block("crew_train") == {"autofeed": True}


@pytest.mark.parametrize("body", [CORRUPT, "- a\n- b\n", "just a string\n",
                                  "crew_train: not-a-mapping\n"])
def test_read_raw_block_never_raises_on_junk(store, yaml_path, body):
    """Fail-safe read: junk in any shape reads as {} so the conveyor's toggles stay OFF."""
    yaml_path.write_text(body, encoding="utf-8")
    assert store.read_raw_block("crew_train") == {}


def test_read_raw_block_copy_is_not_the_stored_dict(store, yaml_path):
    yaml_path.write_text(yaml.safe_dump({"crew_train": {"autofeed": True}}), encoding="utf-8")
    block = store.read_raw_block("crew_train")
    block["autofeed"] = False
    assert store.read_raw_block("crew_train") == {"autofeed": True}


# ============================================================== update_raw_block
def test_update_raw_block_creates_the_file(store, yaml_path):
    assert store.update_raw_block("crew_train", {"autofeed": True}) == {"autofeed": True}
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert raw["crew_train"] == {"autofeed": True}


def test_update_raw_block_preserves_every_other_key(store, yaml_path):
    yaml_path.write_text(yaml.safe_dump({
        "crew_train": {"autofeed": True, "merge_on_pass": True},
        "loop_engine": {"revision": 3},
        "unrelated": {"x": 1},
    }), encoding="utf-8")
    store.update_raw_block("crew_train", {"push_on_merge": True})
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    assert raw["crew_train"] == {"autofeed": True, "merge_on_pass": True, "push_on_merge": True}
    assert raw["loop_engine"] == {"revision": 3}
    assert raw["unrelated"] == {"x": 1}


def test_update_raw_block_rejects_non_mapping_updates(store):
    with pytest.raises(ValueError):
        store.update_raw_block("crew_train", ["autofeed"])


# ================================================= THE FIX: corrupt file is never overwritten
def test_corrupt_yaml_refuses_the_write_and_leaves_the_file_intact(store, yaml_path):
    yaml_path.write_text(CORRUPT, encoding="utf-8")
    before = yaml_path.read_text(encoding="utf-8")
    with pytest.raises(store.SettingsFileCorrupt):
        store.update_raw_block("crew_train", {"autofeed": True})
    assert yaml_path.read_text(encoding="utf-8") == before


def test_non_mapping_document_refuses_the_write(store, yaml_path):
    yaml_path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(store.SettingsFileCorrupt):
        store.update_raw_block("crew_train", {"autofeed": True})
    assert yaml_path.read_text(encoding="utf-8") == "- a\n- b\n"


def test_empty_file_is_not_corrupt(store, yaml_path):
    """An empty document is a legitimately blank settings file, not corruption."""
    yaml_path.write_text("", encoding="utf-8")
    store.update_raw_block("crew_train", {"autofeed": True})
    assert yaml.safe_load(yaml_path.read_text(encoding="utf-8"))["crew_train"]["autofeed"] is True


# =========================================== the conveyor writers inherit the fail-loud contract
@pytest.mark.parametrize("setter,arg", [
    ("set_autofeed_enabled", True),
    ("set_merge_on_pass_enabled", True),
    ("set_push_on_merge_enabled", True),
    ("set_autoclose_panes_enabled", True),
    ("set_autoclose_delay_minutes", 30),
])
def test_conveyor_setters_refuse_a_corrupt_file(store, yaml_path, setter, arg):
    """Before B3 every one of these silently replaced the whole file with {crew_train: ...}."""
    yaml_path.write_text(CORRUPT, encoding="utf-8")
    with pytest.raises(store.SettingsFileCorrupt):
        getattr(settings, setter)(arg)
    assert yaml_path.read_text(encoding="utf-8") == CORRUPT


def test_conveyor_readers_stay_fail_safe_off_on_a_corrupt_file(yaml_path):
    """Only the destructive direction refuses — reads still degrade to OFF/defaults."""
    yaml_path.write_text(CORRUPT, encoding="utf-8")
    assert settings.autofeed_enabled() is False
    assert settings.merge_on_pass_enabled() is False
    assert settings.push_on_merge_enabled() is False
    assert settings.autoclose_panes_enabled() is False
    assert settings.autoclose_delay_minutes() == settings.AUTOCLOSE_DELAY_DEFAULT_MIN


def test_api_train_settings_save_reports_the_failure_instead_of_wiping(yaml_path, tmp_path,
                                                                       monkeypatch):
    """/api/train/settings turns the refusal into a 500 — the operator sees the save fail
    and the settings file survives (the pre-B3 path returned 200 after wiping it)."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    from starlette.testclient import TestClient
    import app as app_mod

    yaml_path.write_text(CORRUPT, encoding="utf-8")
    # NOT entered as a context manager -> no lifespan, so the suite never starts the real
    # poller / archiver / crew auto-resume / loop_engine supervisor / conveyor autofeed
    # against the live daemon (mirrors test_conveyor_merge_push_settings.py's client fixture).
    # This route needs no lifespan: it reads and writes the settings file directly.
    client = TestClient(app_mod.app)
    r = client.post("/api/train/settings", json={"autofeed": True})
    assert r.status_code == 500
    assert r.json()["ok"] is False
    assert yaml_path.read_text(encoding="utf-8") == CORRUPT


# ================================================= the private reach-in is gone (regression guard)
def test_conveyor_settings_does_not_touch_private_store_names():
    import pathlib
    src = pathlib.Path(settings.__file__).read_text(encoding="utf-8")
    body = "\n".join(line for line in src.splitlines() if "``" not in line)
    assert "_SETTINGS_LOCK" not in body
    assert "_atomic_write" not in body
