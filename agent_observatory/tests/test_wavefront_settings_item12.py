"""Item 12 — Wavefront Local-Soldier Settings: switchable coding workspace + custom commands.

Two operator controls land on /settings and flow to ``actions.spawn_wavefront_pane``:

  * **workspace** — a Settings choice for where a NEW soldier codes. Stored TILDE-CONTRACTED
    (item 11 rule — never persist the username). The spawner cwd's a new pane to the resolved
    path; precedence is env ``AGENT_SPAWN_CWD`` > saved value > the config default, and RUNNING
    panes are untouched. An exists flag drives the no-match-no-go badge.
  * **custom_commands** — add/remove ``{name, command}`` rows, delivered to the soldier as the
    fixed-key ``WAVEFRONT_CUSTOM_COMMANDS`` JSON env var (keeps ``WAVEFRONT_ARGV`` frozen). Empty
    list == today's behavior. The store is STRICT on write (empty name/line, bad token, dup, or
    over-limit raises) and LENIENT on load (drops bad rows).

These tests are hermetic: the store binds to a throwaway YAML, and the spawner test monkeypatches
the ptyd seam with a capturing stub so we assert the exact cwd/env/argv WITHOUT a live daemon. The
swap invariant (NO ANTHROPIC_* in a wavefront pane) is re-asserted here so item 12 can't regress it.
"""
from __future__ import annotations

import json

import pytest


@pytest.fixture
def store(tmp_path, monkeypatch):
    """The operator_settings store bound to a throwaway YAML file, no env overrides."""
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    monkeypatch.delenv("AGENT_SPAWN_CWD", raising=False)
    from operator_settings import store as _store
    return _store


# --------------------------------------------------------------------------- store round-trip

def test_default_wavefront_block_is_todays_behavior(store):
    """Fresh install: workspace unset (falls back to the config default), no custom commands, jailed
    (release-jail card defaults), NEITHER exec allowlist ticked, and — two-allowlists card —
    argument containment ON, which is the fail-closed side and changes nothing while both lists are
    empty (nothing is allowlisted, so there is nothing to contain)."""
    saved = store.load()["wavefront"]
    assert saved == {
        "workspace": "", "custom_commands": [],
        "release_from_jail": False, "exec_allowlist": [],
        "exec_allowlist_released": [], "confine_exec_args": True,
    }
    eff = store.effective_wavefront()
    assert eff["workspace"]["source"] == "default"
    assert eff["custom_commands"] == []
    assert eff["release_from_jail"] is False
    assert eff["exec_allowlist"] == []
    assert eff["exec_allowlist_released"] == []
    assert eff["confine_exec_args"] is True


def test_workspace_is_stored_tilde_contracted(store, tmp_path, monkeypatch):
    """An absolute path UNDER home is stored/displayed as ~/… — the username never survives."""
    monkeypatch.setenv("HOME", str(tmp_path))   # both contraction (Path.home) + expansion (expanduser) use $HOME
    (tmp_path / "proj").mkdir()
    out = store.save({"wavefront": {"workspace": str(tmp_path / "proj")}})
    assert out["settings"]["wavefront"]["workspace"] == "~/proj"
    # The effective view resolves it back to an absolute path that EXISTS (badge = ok).
    ws = out["wavefront"]["workspace"]
    assert ws["display"] == "~/proj"
    assert ws["exists"] is True
    assert ws["source"] == "setting"
    assert str(tmp_path) not in ws["display"]  # username hidden in the display form


def test_custom_commands_round_trip(store):
    out = store.save({"wavefront": {"custom_commands": [
        {"name": "deploy", "command": "make deploy"},
        {"name": "test-quick", "command": "pytest -q"},
    ]}})
    assert out["settings"]["wavefront"]["custom_commands"] == [
        {"name": "deploy", "command": "make deploy"},
        {"name": "test-quick", "command": "pytest -q"},
    ]


@pytest.mark.parametrize("bad, needle", [
    ([{"name": "", "command": "x"}], "empty"),
    ([{"name": "has space", "command": "x"}], "invalid"),
    ([{"name": "ok", "command": ""}], "empty"),
    ([{"name": "dup", "command": "1"}, {"name": "dup", "command": "2"}], "duplicate"),
])
def test_save_refuses_bad_custom_commands(store, bad, needle):
    """STRICT on write: empty name/line, bad token, or duplicate => ValueError (surfaced as 400)."""
    with pytest.raises(ValueError) as ei:
        store.save({"wavefront": {"custom_commands": bad}})
    assert needle in str(ei.value)


def test_over_limit_custom_commands_refused(store):
    many = [{"name": f"c{i}", "command": "x"} for i in range(51)]
    with pytest.raises(ValueError):
        store.save({"wavefront": {"custom_commands": many}})


def test_load_drops_invalid_rows_without_raising(store):
    """Hand-edited YAML with junk rows must not crash load — bad entries are dropped."""
    from operator_settings.store import _normalize_wavefront
    got = _normalize_wavefront({"custom_commands": [
        {"name": "good", "command": "ok"},
        {"name": "", "command": "x"},          # empty name
        {"name": "bad name", "command": "y"},  # bad token
        "not-a-dict",
    ]})
    assert got["custom_commands"] == [{"name": "good", "command": "ok"}]


def test_saving_wavefront_preserves_other_blocks(store):
    store.save({"holy_center": {"planning_enabled": False}})
    store.save({"wavefront": {"custom_commands": [{"name": "a", "command": "echo a"}]}})
    data = store.load()
    assert data["holy_center"]["planning_enabled"] is False   # untouched
    assert data["wavefront"]["custom_commands"] == [{"name": "a", "command": "echo a"}]


# --------------------------------------------------------------------------- effective precedence

def test_env_override_wins_over_saved_workspace(store, tmp_path, monkeypatch):
    (tmp_path / "envws").mkdir()
    monkeypatch.setenv("AGENT_SPAWN_CWD", str(tmp_path / "envws"))
    store.save({"wavefront": {"workspace": "~/agent_observatory_v1/sandbox"}})
    ws = store.effective_wavefront_workspace()
    assert ws["source"] == "env"
    assert ws["env_override"] is True
    assert ws["path"] == str(tmp_path / "envws")


# --------------------------------------------------------------------------- spawner (item 12 wiring)

def _capture_spawn(monkeypatch):
    """Replace the ptyd seam with a capturing stub (no live daemon needed)."""
    from observatory import actions
    captured = {}

    def _stub(argv, cwd, env=None, label=None, **kw):
        captured["argv"] = list(argv)
        captured["cwd"] = cwd
        captured["env"] = dict(env or {})
        captured["label"] = label
        return {"id": "sess-item12"}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _stub)
    return actions, captured


def test_spawn_uses_saved_workspace_and_custom_commands(store, tmp_path, monkeypatch):
    """A saved workspace + custom commands flow into the spawn cwd + WAVEFRONT_CUSTOM_COMMANDS env,
    and the swap invariant (no ANTHROPIC_*, frozen argv) is preserved."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "work").mkdir()
    store.save({"wavefront": {
        "workspace": str(tmp_path / "work"),
        "custom_commands": [{"name": "greet", "command": "echo hi"}],
    }})
    actions, cap = _capture_spawn(monkeypatch)

    r = actions.spawn_wavefront_pane("some-model")
    assert r["ok"] is True
    # Workspace switch: the pane spawns in the SAVED workspace, not the config default.
    assert cap["cwd"] == str(tmp_path / "work")
    # Custom commands: delivered as JSON on the fixed-key env var.
    assert json.loads(cap["env"]["WAVEFRONT_CUSTOM_COMMANDS"]) == [{"name": "greet", "command": "echo hi"}]
    # Invariants item 12 must NOT weaken: frozen argv, no ANTHROPIC_*, model on the local endpoint.
    from observatory import config
    assert cap["argv"] == list(config.WAVEFRONT_ARGV)
    assert [k for k in cap["env"] if k.startswith("ANTHROPIC_")] == []
    assert cap["env"]["WAVEFRONT_MODEL"] == "some-model"


def test_spawn_default_workspace_empty_commands_is_todays_behavior(store, monkeypatch):
    """No settings saved: spawn cwd is the config default and the custom-commands var is empty ("")."""
    actions, cap = _capture_spawn(monkeypatch)
    from observatory import config
    r = actions.spawn_wavefront_pane("m")
    assert r["ok"] is True
    assert cap["cwd"] == config.AGENT_SPAWN_CWD
    assert cap["env"]["WAVEFRONT_CUSTOM_COMMANDS"] == ""


def test_explicit_cwd_arg_still_wins(store, tmp_path, monkeypatch):
    """A caller-supplied cwd overrides the settings resolution (compat with existing callers)."""
    store.save({"wavefront": {"workspace": "~/agent_observatory_v1/sandbox"}})
    actions, cap = _capture_spawn(monkeypatch)
    actions.spawn_wavefront_pane("m", cwd="/tmp")
    assert cap["cwd"] == "/tmp"
