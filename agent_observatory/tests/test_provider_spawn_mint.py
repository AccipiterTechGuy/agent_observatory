"""Spawn mint + pane→session registry — stage 2 of the provider transcript source.

The card's shape: when `chat_history.transcript_source` is "provider" AT SPAWN TIME and the CLI
is claude, `spawn_agent_pane` appends `--session-id <uuid4>` and durably records pane_id →
session uuid (plus requested/effective source) so the coordinator can find the transcript after
an observatory restart. Everything else — other CLIs, the "screen" setting, an operator override
whose argv already carries an identity flag — spawns byte-for-byte as today.

Hermetic: settings on a throwaway YAML, store roots per-test (autouse conftest fixture), ptyd
stubbed with a capturing fake.
"""
from __future__ import annotations

import uuid as _uuidlib

import pytest

from observatory import actions, config
from chat_history import provider_session_registry as psr


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(tmp_path / "s.yaml"))
    from operator_settings import store as _settings
    return _settings


@pytest.fixture
def spawns(monkeypatch):
    calls = []
    def _fake_spawn(argv, cwd, **kw):
        calls.append((list(argv), cwd, kw))
        return {"id": f"ptyd-fake-{len(calls)}", "label": kw.get("label")}
    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    return calls


# ------------------------------------------------------------------ the mint, when asked for

def test_provider_claude_spawn_appends_a_minted_session_id(settings, spawns):
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("claude")
    assert r["ok"] is True
    argv, cwd, _ = spawns[0]
    assert argv[:-2] == config.agent_argv("claude"), "the allowlisted argv is untouched ahead of the mint"
    assert argv[-2] == "--session-id"
    minted = argv[-1]
    assert str(_uuidlib.UUID(minted)) == minted, "the appended id is a well-formed uuid"
    assert _uuidlib.UUID(minted).version == 4
    # the mapping is durable and complete
    rec = psr.lookup(r["pane_id"])
    assert rec is not None
    assert rec["session_uuid"] == minted
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "provider"
    assert rec["fallback_reason"] == ""
    assert rec["cli"] == "claude"
    assert rec["cwd"] == cwd


def test_two_spawns_mint_two_distinct_uuids(settings, spawns):
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r1 = actions.spawn_agent_pane("claude")
    r2 = actions.spawn_agent_pane("claude")
    u1 = psr.lookup(r1["pane_id"])["session_uuid"]
    u2 = psr.lookup(r2["pane_id"])["session_uuid"]
    assert u1 != u2
    assert len(psr.provider_panes()) == 2


def test_transcript_path_is_fully_determined_by_cwd_and_uuid(settings, spawns):
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("claude", cwd="/srv/example/agent_observatory_clone/sandbox")
    rec = psr.lookup(r["pane_id"])
    # the slug: / and _ (and . and space — vendor_ingest's measured transform) each become -
    assert rec["transcript_path"] == (
        "~/.claude/projects/-srv-example-agent-observatory-clone-sandbox/"
        + rec["session_uuid"] + ".jsonl")


# ------------------------------------------------------------------ everything else: today

def test_screen_setting_spawns_byte_for_byte_as_today(settings, spawns):
    """Default setting: no flag, no registry entry — the do-nothing case IS the old behaviour."""
    assert settings.chat_transcript_source() == "screen"
    r = actions.spawn_agent_pane("claude")
    argv, cwd, kw = spawns[0]
    assert argv == config.agent_argv("claude"), "no --session-id under the default setting"
    assert psr.lookup(r["pane_id"]) is None
    assert not psr.provider_panes()


def test_other_clis_never_mint_even_under_provider(settings, spawns):
    """The shell kinds (and every unlisted CLI) stay screen-only under the provider
    setting. codex LEFT the CLI list with the 2026-08-14 extension, kimi and qwen after it on
    the same track, grok on its own gated card, opencode on 2026-08-15 (the first
    SQLite-store lane), hermes the same day (the second — `~/.hermes/state.db`, bound by
    cwd+first-turn window, no prompts), and antigravity the same day (the eighth lane —
    transcript_full.jsonl, bound by the pane's held `presence/<conversationId>.lock`):
    all EIGHT agent CLIs are governed now (bound by post-spawn discovery, never a mint —
    claude excepted) and their provider-spawn behaviour lives in their own test files. What
    remains here is the other button population: the shells were never agent CLIs."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    for agent in ("bash", "python", "top", "vim"):
        r = actions.spawn_agent_pane(agent)
        assert r["ok"] is True
        assert psr.lookup(r["pane_id"]) is None
    for argv, _, _ in spawns:
        assert "--session-id" not in argv


def test_a_running_pane_keeps_its_source_when_the_setting_flips(settings, spawns):
    """The no-mid-session-switching rule: the setting is read once, at spawn. A pane spawned
    under "screen" stays screen after the flip; a pane spawned under "provider" keeps its
    record after flipping back."""
    r_screen = actions.spawn_agent_pane("claude")
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r_provider = actions.spawn_agent_pane("claude")
    settings.save({"chat_history": {"transcript_source": "screen"}})
    r_screen2 = actions.spawn_agent_pane("claude")
    assert psr.lookup(r_screen["pane_id"]) is None
    assert psr.lookup(r_screen2["pane_id"]) is None
    rec = psr.lookup(r_provider["pane_id"])
    assert rec is not None and rec["effective_source"] == "provider"


def test_an_operator_override_carrying_resume_is_out_of_scope_and_says_so(settings, spawns, monkeypatch):
    """A spawn-command override with --resume (or --session-id, -c, -r, --continue) owns the
    session identity: no second flag is appended, the pane is screen PERMANENTLY, and the
    record labels it rather than staying silent."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    base = config.agent_argv("claude")
    monkeypatch.setattr(config, "agent_argv",
                        lambda agent: [*base, "--resume"] if agent == "claude" else base)
    r = actions.spawn_agent_pane("claude")
    argv, _, _ = spawns[0]
    assert "--session-id" not in argv
    rec = psr.lookup(r["pane_id"])
    assert rec["requested_source"] == "provider"
    assert rec["effective_source"] == "screen"
    assert "spawn_argv_carries_identity_flag" in rec["fallback_reason"]
    assert "--resume" in rec["fallback_reason"]
    assert not psr.provider_panes(), "an out-of-scope pane is not a provider pane"


def test_registry_write_failure_never_kills_the_spawn(settings, spawns, monkeypatch):
    settings.save({"chat_history": {"transcript_source": "provider"}})
    monkeypatch.setattr(psr, "record_spawn",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    r = actions.spawn_agent_pane("claude")
    assert r["ok"] is True, "the pane spawned; it simply stays on the screen path"


def test_registry_survives_reload_the_restart_half_of_durability(settings, spawns):
    """The registry is a file, not process state: a fresh read (what a restarted observatory
    does) sees the same record."""
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("claude")
    before = psr.lookup(r["pane_id"])
    # fresh read from disk — lookup() takes no cache, so this asserts the WRITE was durable
    raw = psr.registry_path().read_text(encoding="utf-8")
    assert before["session_uuid"] in raw
    assert psr.lookup(r["pane_id"]) == before


# ------------------------------------------------------------------ the mark_* doors

def test_mark_fallback_is_permanent_and_visible(settings, spawns):
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("claude")
    out = psr.mark_fallback(r["pane_id"], "transcript_never_appeared")
    assert out["effective_source"] == "screen"
    assert out["fallback_reason"] == "transcript_never_appeared"
    assert out["requested_source"] == "provider", "what was asked for stays on record"
    assert psr.lookup(r["pane_id"])["effective_source"] == "screen"
    assert not psr.provider_panes()


def test_mark_health_stop_keeps_provider_but_stops_growth(settings, spawns):
    settings.save({"chat_history": {"transcript_source": "provider"}})
    r = actions.spawn_agent_pane("claude")
    psr.mark_first_reply_written(r["pane_id"])
    out = psr.mark_health_stop(r["pane_id"], "sessionId disappeared from records")
    assert out["effective_source"] == "provider", "written turns stay the Conversation"
    assert out["health"]["stopped"] is True
    assert "sessionId" in out["health"]["diagnostic"]
    assert out["first_reply_written"] is True
