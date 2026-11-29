"""Two-allowlists card — Settings store + spawn delivery for the exec tick-grid.

Three new operator controls in the WAVEFRONT — LOCAL SOLDIER section, all defaulting to today's
behavior:

  * **exec_allowlist_released** — default [] (a released soldier keeps blanket auto-approve exactly
    as before this card). Delivered as ``WAVEFRONT_EXEC_ALLOWLIST_RELEASED`` (JSON array).
  * **confine_exec_args** — default True. Delivered as ``WAVEFRONT_CONFINE_EXEC_ARGS`` ("1"/"0").
  * the exec **CATALOG** + **safe-defaults** + the ⚠ **escape flags**, served to the Settings page
    from the soldier's own ``holo_army.wavefront.gate.catalog`` so the marking has ONE source.

Same discipline as the shipped pair: STRICT on write, LENIENT on load, next-spawn-only. Hermetic —
throwaway YAML, stubbed ptyd seam, no live daemon.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# Pin `holo_army` to the checkout THIS test file lives in. A sibling test (test_ha_s_c.py) inserts
# `config.WAVEFRONT_SRC_DIR`'s root at sys.path[0], which is an ABSOLUTE path into the main repo — so
# in a worktree, whichever test imports first decides which copy of the soldier gets tested. Without
# this, running the suite from a worktree silently exercises the main repo's gate and these
# assertions become meaningless (they pass or fail for the wrong reason).
_SUITE_ROOT = str(Path(__file__).resolve().parents[2])
if sys.path[0] != _SUITE_ROOT:
    sys.path.insert(0, _SUITE_ROOT)
for _name in [m for m in sys.modules if m == "holo_army" or m.startswith("holo_army.")]:
    if not str(getattr(sys.modules[_name], "__file__", "") or "").startswith(_SUITE_ROOT):
        del sys.modules[_name]


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    monkeypatch.delenv("AGENT_SPAWN_CWD", raising=False)
    from operator_settings import store as _store
    return _store


# --------------------------------------------------------------------- defaults == today's behavior
def test_defaults_are_todays_behavior(store):
    wf = store.load()["wavefront"]
    assert wf["exec_allowlist"] == []
    assert wf["exec_allowlist_released"] == []
    assert wf["confine_exec_args"] is True
    assert store.effective_wavefront_exec_allowlist_released() == []
    assert store.effective_wavefront_confine_exec_args() is True


def test_released_allowlist_round_trip(store):
    out = store.save({"wavefront": {"exec_allowlist_released": ["ls", "git status"]}})
    assert out["settings"]["wavefront"]["exec_allowlist_released"] == ["ls", "git status"]
    assert store.effective_wavefront_exec_allowlist_released() == ["ls", "git status"]


def test_the_two_lists_are_independent(store):
    store.save({"wavefront": {"exec_allowlist": ["ls"], "exec_allowlist_released": ["git status"]}})
    assert store.effective_wavefront_exec_allowlist() == ["ls"]
    assert store.effective_wavefront_exec_allowlist_released() == ["git status"]


def test_confine_round_trip(store):
    store.save({"wavefront": {"confine_exec_args": False}})
    assert store.effective_wavefront_confine_exec_args() is False
    store.save({"wavefront": {"confine_exec_args": True}})
    assert store.effective_wavefront_confine_exec_args() is True


def test_released_list_is_strict_on_write(store):
    with pytest.raises(ValueError):
        store.save({"wavefront": {"exec_allowlist_released": ["ls", "ls"]}})   # duplicate
    with pytest.raises(ValueError):
        store.save({"wavefront": {"exec_allowlist_released": [""]}})           # empty entry
    with pytest.raises(ValueError):
        store.save({"wavefront": {"exec_allowlist_released": "ls"}})           # not a list


def test_released_list_is_lenient_on_load(store, tmp_path):
    path = tmp_path / "s.yaml"
    path.write_text(
        "wavefront:\n"
        "  exec_allowlist_released:\n"
        "    - ls\n"
        "    - ''\n"
        "    - ls\n"
        "    - 42\n", encoding="utf-8")
    assert store.load()["wavefront"]["exec_allowlist_released"] == ["ls"]


def test_a_saved_block_without_the_new_keys_still_loads_contained(store, tmp_path):
    """An operator's PRE-card YAML: no released list, no containment key. Containment must come up
    ON (the fail-closed side) and the released list empty (== today's release)."""
    (tmp_path / "s.yaml").write_text(
        "wavefront:\n  release_from_jail: true\n  exec_allowlist:\n    - python3\n", encoding="utf-8")
    wf = store.load()["wavefront"]
    assert wf["exec_allowlist"] == ["python3"]
    assert wf["exec_allowlist_released"] == []
    assert wf["confine_exec_args"] is True


# --------------------------------------------------------------------- non-catalog entries survive
def test_a_non_catalog_entry_survives_a_load_render_save_round_trip(store):
    """The one unacceptable outcome would be silently discarding an operator's saved policy on
    upgrade. A hand-typed entry is not in the catalog — it must still load, be offered to the grid,
    and save back unchanged."""
    hand_typed = "mycompany-deploy --dry-run"
    store.save({"wavefront": {"exec_allowlist": [hand_typed, "ls"]}})
    eff = store.effective_wavefront()
    assert hand_typed in eff["exec_allowlist"]
    assert hand_typed not in {e["command"] for e in eff["exec_catalog"]}   # genuinely custom
    assert hand_typed in eff["exec_escape_flags"]                          # still ⚠-classified
    # re-save exactly what the grid would collect back
    store.save({"wavefront": {"exec_allowlist": eff["exec_allowlist"]}})
    assert store.effective_wavefront_exec_allowlist() == [hand_typed, "ls"]


def test_escape_flags_mark_a_hand_typed_dangerous_entry(store):
    store.save({"wavefront": {"exec_allowlist": ["curl -sL", "ls"]}})
    flags = store.effective_wavefront()["exec_escape_flags"]
    assert flags["curl -sL"] is True
    assert flags["ls"] is False


# --------------------------------------------------------------------- the catalog served to the UI
def test_catalog_is_served_and_marked(store):
    eff = store.effective_wavefront()
    catalog = eff["exec_catalog"]
    assert catalog, "the Settings grid needs the catalog"
    by_cmd = {e["command"]: e for e in catalog}
    for ordinary in ("ls", "pwd", "cat", "python3", "git status"):
        assert by_cmd[ordinary]["escape_class"] is False
    for dangerous in ("bash", "sh", "sudo", "curl", "wget", "nc", "ssh", "python3 -c"):
        assert by_cmd[dangerous]["escape_class"] is True, dangerous
        assert by_cmd[dangerous]["confirm"] is True


def test_safe_defaults_are_served_and_are_not_auto_ticked(store):
    eff = store.effective_wavefront()
    assert "ls" in eff["exec_safe_defaults"] and "pwd" in eff["exec_safe_defaults"]
    assert eff["exec_allowlist"] == [], "nothing may be ticked by default"


# --------------------------------------------------------------------- spawner wiring
def _capture_spawn(monkeypatch):
    from observatory import actions
    captured = {}

    def _stub(argv, cwd, env=None, label=None, **kw):
        captured["argv"] = list(argv)
        captured["env"] = dict(env or {})
        return {"id": "sess-two-allowlists"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _stub)
    return actions, captured


def test_spawn_defaults_deliver_todays_behavior(store, monkeypatch):
    actions, cap = _capture_spawn(monkeypatch)
    assert actions.spawn_wavefront_pane("m")["ok"] is True
    assert cap["env"]["WAVEFRONT_EXEC_ALLOWLIST_RELEASED"] == ""
    assert cap["env"]["WAVEFRONT_CONFINE_EXEC_ARGS"] == "1"


def test_spawn_delivers_the_released_allowlist(store, monkeypatch):
    store.save({"wavefront": {"release_from_jail": True,
                              "exec_allowlist_released": ["ls", "git status"]}})
    actions, cap = _capture_spawn(monkeypatch)
    actions.spawn_wavefront_pane("m")
    assert cap["env"]["WAVEFRONT_RELEASE_JAIL"] == "1"
    assert json.loads(cap["env"]["WAVEFRONT_EXEC_ALLOWLIST_RELEASED"]) == ["ls", "git status"]


def test_spawn_delivers_containment_off_when_unticked(store, monkeypatch):
    store.save({"wavefront": {"confine_exec_args": False}})
    actions, cap = _capture_spawn(monkeypatch)
    actions.spawn_wavefront_pane("m")
    assert cap["env"]["WAVEFRONT_CONFINE_EXEC_ARGS"] == "0"


def test_spawn_keeps_the_frozen_argv_and_no_anthropic_env(store, monkeypatch):
    store.save({"wavefront": {"exec_allowlist_released": ["ls"], "confine_exec_args": False}})
    actions, cap = _capture_spawn(monkeypatch)
    actions.spawn_wavefront_pane("m")
    from observatory import config
    assert cap["argv"] == list(config.WAVEFRONT_ARGV)
    assert [k for k in cap["env"] if k.startswith("ANTHROPIC_")] == []


def test_the_delivered_env_reproduces_the_operators_policy_in_the_gate(store, monkeypatch, tmp_path):
    """End-to-end across the seam: what Settings saved -> what the spawner delivers -> what the
    soldier's own Gate then decides. This is the wiring the card calls 'connected'."""
    store.save({"wavefront": {"release_from_jail": True, "exec_allowlist_released": ["ls"]}})
    actions, cap = _capture_spawn(monkeypatch)
    actions.spawn_wavefront_pane("m")
    env = cap["env"]

    from holo_army.wavefront.gate.policy import (
        Gate, confine_exec_args_from_env, exec_allowlist_released_from_env,
        release_from_jail_from_env,
    )
    ws = tmp_path / "ws"
    (ws / "subdir").mkdir(parents=True)
    gate = Gate(ws,
                auto_approve_exec=release_from_jail_from_env(env),
                exec_allowlist_released=exec_allowlist_released_from_env(env),
                confine_exec_args=confine_exec_args_from_env(env))
    assert gate.authorize("exec", detail="ls subdir").allowed is True
    assert gate.authorize("exec", detail="ls /etc").allowed is False      # containment holds
    assert gate.authorize("exec", detail="curl http://x").allowed is False  # ceiling holds
