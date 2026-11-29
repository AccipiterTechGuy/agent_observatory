"""Release-jail card — Settings: "Release local AI from jail" checkbox + exec allowlist.

Two more operator controls in the WAVEFRONT — LOCAL SOLDIER Settings section, alongside the item-12
workspace/custom-commands pair:

  * **release_from_jail** — default OFF (today's jailed behavior). Delivered to the spawner as the
    fixed-key ``WAVEFRONT_RELEASE_JAIL`` env var ("1"/"").
  * **exec_allowlist** — default [] (today's fully-gated behavior). Delivered as the fixed-key
    ``WAVEFRONT_EXEC_ALLOWLIST`` JSON array.

Both apply to the NEXT spawn only; both are STRICT on write (bad shape/over-limit raises) and LENIENT
on load (drops bad entries, never crashes). Hermetic: the store binds to a throwaway YAML and the
spawner test stubs the ptyd seam (no live daemon).
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    monkeypatch.delenv("AGENT_SPAWN_CWD", raising=False)
    from operator_settings import store as _store
    return _store


# --------------------------------------------------------------------------- release_from_jail

def test_release_from_jail_round_trip(store):
    out = store.save({"wavefront": {"release_from_jail": True}})
    assert out["settings"]["wavefront"]["release_from_jail"] is True
    assert out["wavefront"]["release_from_jail"] is True
    assert store.effective_wavefront_release_from_jail() is True

    store.save({"wavefront": {"release_from_jail": False}})
    assert store.effective_wavefront_release_from_jail() is False


def test_release_from_jail_defaults_false_when_key_absent(store, tmp_path):
    """An old settings file (pre-card, no release_from_jail key at all) stays valid and jailed."""
    (tmp_path / "s.yaml").write_text("wavefront:\n  workspace: ''\n  custom_commands: []\n", encoding="utf-8")
    assert store.load()["wavefront"]["release_from_jail"] is False
    assert store.effective_wavefront_release_from_jail() is False


def test_release_from_jail_coerces_truthy_values(store):
    store.save({"wavefront": {"release_from_jail": 1}})
    assert store.load()["wavefront"]["release_from_jail"] is True


# --------------------------------------------------------------------------- exec_allowlist

def test_exec_allowlist_round_trip(store):
    out = store.save({"wavefront": {"exec_allowlist": ["python3", "pytest", "pip install"]}})
    assert out["settings"]["wavefront"]["exec_allowlist"] == ["python3", "pytest", "pip install"]
    assert store.effective_wavefront_exec_allowlist() == ["python3", "pytest", "pip install"]


def test_exec_allowlist_empty_is_todays_behavior(store):
    saved = store.load()["wavefront"]
    assert saved["exec_allowlist"] == []
    assert store.effective_wavefront_exec_allowlist() == []


@pytest.mark.parametrize("bad, needle", [
    ([""], "empty"),
    (["x" * 2001], "too long"),
    (["a", "a"], "duplicate"),
    ([1, 2], "must be a string"),
])
def test_save_refuses_bad_exec_allowlist_entries(store, bad, needle):
    with pytest.raises(ValueError) as ei:
        store.save({"wavefront": {"exec_allowlist": bad}})
    assert needle in str(ei.value)


def test_save_refuses_non_list_exec_allowlist(store):
    with pytest.raises(ValueError):
        store.save({"wavefront": {"exec_allowlist": "python3"}})


def test_over_limit_exec_allowlist_refused(store):
    many = [f"cmd{i}" for i in range(51)]
    with pytest.raises(ValueError):
        store.save({"wavefront": {"exec_allowlist": many}})


def test_load_drops_invalid_allowlist_entries_without_raising(store):
    from operator_settings.store import _normalize_wavefront
    got = _normalize_wavefront({"exec_allowlist": ["good", "", 5, "good", "x" * 2001]})
    assert got["exec_allowlist"] == ["good"]


def test_saving_exec_allowlist_preserves_other_wavefront_fields(store):
    store.save({"wavefront": {"workspace": "", "custom_commands": [{"name": "a", "command": "echo a"}]}})
    store.save({"wavefront": {"exec_allowlist": ["python3"]}})
    data = store.load()
    assert data["wavefront"]["custom_commands"] == [{"name": "a", "command": "echo a"}]
    assert data["wavefront"]["exec_allowlist"] == ["python3"]


def test_saving_wavefront_preserves_other_top_level_blocks(store):
    store.save({"holy_center": {"planning_enabled": False}})
    store.save({"wavefront": {"release_from_jail": True, "exec_allowlist": ["pytest"]}})
    data = store.load()
    assert data["holy_center"]["planning_enabled"] is False   # untouched
    assert data["wavefront"]["release_from_jail"] is True
    assert data["wavefront"]["exec_allowlist"] == ["pytest"]


# --------------------------------------------------------------------------- spawner wiring

def _capture_spawn(monkeypatch):
    from observatory import actions
    captured = {}

    def _stub(argv, cwd, env=None, label=None, **kw):
        captured["argv"] = list(argv)
        captured["cwd"] = cwd
        captured["env"] = dict(env or {})
        captured["label"] = label
        return {"id": "sess-release-jail"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _stub)
    return actions, captured


def test_spawn_env_key_absent_when_not_released(store, monkeypatch):
    """Checkbox OFF (default): the env key is empty and no allowlist is delivered — today's behavior."""
    actions, cap = _capture_spawn(monkeypatch)
    r = actions.spawn_wavefront_pane("m")
    assert r["ok"] is True
    assert cap["env"]["WAVEFRONT_RELEASE_JAIL"] == ""
    assert cap["env"]["WAVEFRONT_EXEC_ALLOWLIST"] == ""


def test_spawn_sets_release_jail_env_key_when_enabled(store, monkeypatch):
    store.save({"wavefront": {"release_from_jail": True}})
    actions, cap = _capture_spawn(monkeypatch)
    r = actions.spawn_wavefront_pane("m")
    assert r["ok"] is True
    assert cap["env"]["WAVEFRONT_RELEASE_JAIL"] == "1"


def test_spawn_sets_exec_allowlist_json_env_key(store, monkeypatch):
    store.save({"wavefront": {"exec_allowlist": ["python3", "pytest"]}})
    actions, cap = _capture_spawn(monkeypatch)
    r = actions.spawn_wavefront_pane("m")
    assert r["ok"] is True
    assert json.loads(cap["env"]["WAVEFRONT_EXEC_ALLOWLIST"]) == ["python3", "pytest"]


def test_spawn_still_has_no_anthropic_env_and_frozen_argv(store, monkeypatch):
    """The release-jail card must not weaken the existing swap invariants."""
    store.save({"wavefront": {"release_from_jail": True, "exec_allowlist": ["python3"]}})
    actions, cap = _capture_spawn(monkeypatch)
    actions.spawn_wavefront_pane("m")
    from observatory import config
    assert cap["argv"] == list(config.WAVEFRONT_ARGV)
    assert [k for k in cap["env"] if k.startswith("ANTHROPIC_")] == []
