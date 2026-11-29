"""Settings § "Crew Train defaults" — display-only role_defaults + agent switch surface.

Covers ``train_store.describe_agent_config`` (re-reads ``agent_config.json`` fresh, no
caching) and the ``GET /api/train/agent_config`` route it backs, against a throwaway
``OBSERVATORY_TRAIN_DIR`` — no real board/config file touched. Also a smoke check that
the (unrelated) Settings page still renders with the new section present.
"""
from __future__ import annotations

import importlib
import json

import pytest
from starlette.testclient import TestClient

import train_store as ts

# Same T1.5 shape the other train tests seed — includes an agent with an EMPTY
# efforts list (opencode) so the "auto only" no-switch-surface path is covered.
_CFG = {
    "agents": {
        "claude": {"setup_template": ["/model {model}", "/effort {effort}"],
                   "models": ["fable", "opus", "sonnet", "haiku"],
                   "efforts": ["low", "medium", "high", "xhigh", "max"]},
        "codex": {"setup_template": ["/model {model}", "/effort {effort}"],
                  "models": ["gpt-5.5"],
                  "efforts": ["minimal", "low", "medium", "high", "xhigh"]},
        "opencode": {"setup_template": ["/model {model}"], "models": ["big-pickle"], "efforts": []},
    },
    "role_defaults": {
        "SU": {"agent": "claude", "model": "opus", "effort": "high"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    },
}


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    importlib.reload(ts)
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")
    yield ts


def test_describe_agent_config_shape(store):
    d = store.describe_agent_config()
    assert d["ok"] is True
    assert d["auto"] == "auto"
    assert d["role_defaults"]["SU"] == {"agent": "claude", "model": "opus", "effort": "high"}
    assert d["role_defaults"]["CO"] == {"agent": "claude", "model": "sonnet", "effort": "auto"}
    assert d["role_defaults"]["AU"] == {"agent": "codex", "model": "auto", "effort": "auto"}
    assert d["agents"]["claude"]["models"] == ["fable", "opus", "sonnet", "haiku"]
    assert d["agents"]["claude"]["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    # empty efforts list handled — no fabricated options
    assert d["agents"]["opencode"]["models"] == ["big-pickle"]
    assert d["agents"]["opencode"]["efforts"] == []


def test_describe_agent_config_rereads_file_no_caching(store):
    first = store.describe_agent_config()
    assert first["role_defaults"]["CO"]["model"] == "sonnet"

    edited = json.loads(json.dumps(_CFG))
    edited["role_defaults"]["CO"]["model"] = "haiku"
    (store._agent_config_file()).write_text(json.dumps(edited), encoding="utf-8")

    second = store.describe_agent_config()
    assert second["role_defaults"]["CO"]["model"] == "haiku"


def test_describe_agent_config_missing_file_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    importlib.reload(ts)
    d = ts.describe_agent_config()
    assert d["ok"] is True
    assert d["agents"] == {}
    # falls back to the hardcoded ROLE_DEFAULTS when agent_config.json is absent
    assert d["role_defaults"]["SU"]["agent"] == "claude"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_TRAIN_DIR", str(tmp_path / "train"))
    (tmp_path / "train").mkdir(parents=True, exist_ok=True)
    (tmp_path / "train" / "agent_config.json").write_text(json.dumps(_CFG), encoding="utf-8")

    import app as appmod
    # NOT entered as a context manager → lifespan (poller/loop_engine) never starts.
    return TestClient(appmod.app)


def test_api_train_agent_config_endpoint(client):
    r = client.get("/api/train/agent_config")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["role_defaults"]["AU"] == {"agent": "codex", "model": "auto", "effort": "auto"}
    assert d["agents"]["opencode"]["efforts"] == []


def test_settings_page_still_renders(client):
    r = client.get("/settings")
    assert r.status_code == 200
    assert "Crew Train defaults" in r.text


# ---------------------------------------------------------- write_role_defaults (store)
def test_write_role_defaults_round_trip_preserves_agents_and_comment(store):
    before_raw = json.loads((store._agent_config_file()).read_text(encoding="utf-8"))
    new_defaults = {
        "SU": {"agent": "codex", "model": "gpt-5.5", "effort": "high"},
        "CO": {"agent": "claude", "model": "haiku", "effort": "auto"},
        "AU": {"agent": "opencode", "model": "big-pickle", "effort": "auto"},
    }
    out = store.write_role_defaults(new_defaults)
    assert out["ok"] is True
    assert out["role_defaults"] == new_defaults

    after_raw = json.loads((store._agent_config_file()).read_text(encoding="utf-8"))
    assert after_raw["role_defaults"] == new_defaults
    # agents lists + _comment survive byte-identical (untouched by the save)
    assert after_raw["agents"] == before_raw["agents"]
    assert after_raw.get("_comment") == before_raw.get("_comment")


def test_write_role_defaults_invalid_agent_rejected_file_untouched(store):
    before_raw = (store._agent_config_file()).read_text(encoding="utf-8")
    bad = {
        "SU": {"agent": "not-a-real-agent", "model": "auto", "effort": "auto"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    }
    with pytest.raises(ts.InvalidField):
        store.write_role_defaults(bad)
    assert (store._agent_config_file()).read_text(encoding="utf-8") == before_raw


def test_write_role_defaults_agent_auto_rejected(store):
    bad = {
        "SU": {"agent": "auto", "model": "auto", "effort": "auto"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    }
    with pytest.raises(ts.InvalidField):
        store.write_role_defaults(bad)


def test_write_role_defaults_invalid_model_for_agent_rejected(store):
    bad = {
        "SU": {"agent": "claude", "model": "gpt-5.5", "effort": "high"},  # gpt-5.5 is codex's, not claude's
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    }
    with pytest.raises(ts.InvalidField):
        store.write_role_defaults(bad)


def test_write_role_defaults_invalid_effort_for_agent_rejected(store):
    bad = {
        "SU": {"agent": "claude", "model": "opus", "effort": "minimal"},  # minimal is codex's, not claude's
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    }
    with pytest.raises(ts.InvalidField):
        store.write_role_defaults(bad)


# ------------------------------------------------------- POST /api/train/agent_config/role_defaults
def test_api_save_role_defaults_valid(client, tmp_path):
    new_defaults = {
        "SU": {"agent": "codex", "model": "gpt-5.5", "effort": "high"},
        "CO": {"agent": "claude", "model": "haiku", "effort": "auto"},
        "AU": {"agent": "opencode", "model": "big-pickle", "effort": "auto"},
    }
    before = (tmp_path / "train" / "agent_config.json").read_text(encoding="utf-8")
    r = client.post("/api/train/agent_config/role_defaults", json=new_defaults)
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert d["role_defaults"] == new_defaults
    after = (tmp_path / "train" / "agent_config.json").read_text(encoding="utf-8")
    assert before != after
    after_raw = json.loads(after)
    assert after_raw["role_defaults"] == new_defaults
    assert after_raw["agents"] == json.loads(before)["agents"]


def test_api_save_role_defaults_invalid_400(client, tmp_path):
    before = (tmp_path / "train" / "agent_config.json").read_text(encoding="utf-8")
    bad = {
        "SU": {"agent": "auto", "model": "auto", "effort": "auto"},
        "CO": {"agent": "claude", "model": "sonnet", "effort": "auto"},
        "AU": {"agent": "codex", "model": "auto", "effort": "auto"},
    }
    r = client.post("/api/train/agent_config/role_defaults", json=bad)
    assert r.status_code == 400
    d = r.json()
    assert d["ok"] is False
    assert "agent" in d["error"].lower()
    after = (tmp_path / "train" / "agent_config.json").read_text(encoding="utf-8")
    assert after == before


# ------------------------------------------------------- new-card seeding reflects saved defaults
def test_new_card_seeds_from_saved_defaults(store):
    new_defaults = {
        "SU": {"agent": "codex", "model": "gpt-5.5", "effort": "high"},
        "CO": {"agent": "opencode", "model": "big-pickle", "effort": "auto"},
        "AU": {"agent": "claude", "model": "haiku", "effort": "medium"},
    }
    store.write_role_defaults(new_defaults)
    card = store.create_card(title="a fresh spec")
    assert card["loadout"] == new_defaults


def test_get_agent_config_fresh_after_save(client):
    new_defaults = {
        "SU": {"agent": "codex", "model": "gpt-5.5", "effort": "high"},
        "CO": {"agent": "claude", "model": "haiku", "effort": "auto"},
        "AU": {"agent": "opencode", "model": "big-pickle", "effort": "auto"},
    }
    r1 = client.post("/api/train/agent_config/role_defaults", json=new_defaults)
    assert r1.status_code == 200
    r2 = client.get("/api/train/agent_config")
    assert r2.status_code == 200
    assert r2.json()["role_defaults"] == new_defaults
