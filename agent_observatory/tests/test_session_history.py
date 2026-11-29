"""History view — transcript resolution + read, the capture-fallback store, endpoint.

Covers the "see more text" feature:
  * transcript.py — cwd->project slug, rare-token fingerprint, candidate scoring
    (the right same-cwd file wins; nothing-matches refuses to guess), JSONL tail-parse
    for claude + codex shapes;
  * session_store.py — longest-overlap delta append (repaint => 0), bounded, prune;
  * GET /api/session_log shape (transcript feed + capture fallback).

All read-only: fixtures are written under pytest's tmp_path, never the real dirs.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path

import pytest

from observatory import transcript, session_store, config


@pytest.fixture(autouse=True)
def _isolate_hermes_persistence(tmp_path, monkeypatch):
    """Keep all persistence under pytest's tmp_path (never the real pane_logs), and start each test
    with clean in-memory caches so state can't leak between tests. Isolating CHAT_HISTORY_DIR matters
    now that the Conversation view sources from chat_history: an UNMAPPED test pane must resolve to no
    chat (so the screen-parse path under test runs), and the per-pane convo cache must start empty."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat_history")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    appmod._CONVO_CACHE.clear()
    yield


# ---- session_store (capture fallback) --------------------------------------

def test_store_delta_dedups_repaint():
    s = session_store.SessionStore()
    frame = "line a\nline b\nline c"
    assert s.ingest_capture("%1", frame, now=1.0) == 3
    assert s.ingest_capture("%1", frame, now=2.0) == 0       # identical repaint -> nothing new
    # one new line scrolled in at the bottom (top overlaps)
    assert s.ingest_capture("%1", "line b\nline c\nline d", now=3.0) == 1
    assert s.text("%1").splitlines()[-1] == "line d"


def test_store_prune_and_bounded():
    s = session_store.SessionStore()
    s.ingest_capture("%1", "x", now=1.0)
    s.ingest_capture("%2", "y", now=2.0)
    assert s.prune(["%1"]) == 1          # %2 dropped
    assert s.text("%2") == "" and s.text("%1") == "x"


# ---- endpoint --------------------------------------------------------------

def test_api_session_log_shape(monkeypatch):
    appmod = importlib.import_module("app")
    # Phase E: the Conversation view is SCREEN-driven. A claude pane is recognised via _agent_process
    # (/proc) and parsed from its rendered terminal — no JSONL read. Source tags by kind ("claude").
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "❯ hi\n\n● hello world\n")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "claude"))

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "claude"
    assert "hello world" in d["lines"]
    assert d["total"] == len(d["lines"])


def test_api_session_log_pending_agent_does_not_flash_capture(monkeypatch):
    appmod = importlib.import_module("app")
    raw = "Working... esc to interrupt\n╭─ raw terminal chrome ─╮"
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "codex"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "codex"))
    # codex is a history kind → the Conversation consults _convo_from_history first; pin it empty so
    # the test is deterministic (no stored chat for "%4") and exercises the raw-screen-vs-pending path.
    # A11: the session-log lane lives in api/pane_live.py — patch it THERE (`app._convo_from_history`
    # is only a re-export, so a patch on it would leave the handler calling the real helper).
    monkeypatch.setattr(importlib.import_module("api.pane_live"), "_convo_from_history", lambda addr: [])

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "pending"
    assert d["lines"] == []
    assert raw not in "\n".join(d["lines"])


def test_api_session_log_unresolved_hermes_uses_hermes_source(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    raw = "\n".join([
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "1",
        "( ͡° ͜ʖ ͡°) synthesizing...",
        "A clean Hermes model reply.",
        "⚕ MiniMax-M3 · 10% · 21m",
    ])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    assert r.status_code == 200
    d = r.json()
    text = "\n".join(d["lines"])
    assert d["source"] == "hermes"
    assert "A clean Hermes model reply." in text
    assert "msg=interrupt" not in text and "MiniMax" not in text and "synthesizing" not in text


def test_api_session_log_unresolved_hermes_noise_only_returns_pending(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda addr: [])
    raw = "\n".join([
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "1",
        "50",
        "413",
        "⚕ MiniMax-M3 · 10% · 21m",
    ])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "pending"
    assert d["lines"] == []


def test_api_session_log_unresolved_hermes_keeps_last_clean_reply(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda addr: [])
    frames = [
        "\n".join([
            "╭─ ⚕ Hermes ──────────────────╮",
            "A clean cached Hermes reply.",
            "╰──────────────────────────────╯",
        ]),
        "❯",
    ]
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: frames[0])
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            first = await c.get("/api/session_log/%254?tools=0")
            frames[0] = frames[1]
            second = await c.get("/api/session_log/%254?tools=0")
            return first, second

    first, second = asyncio.run(_go())
    assert first.status_code == 200 and second.status_code == 200
    d1 = first.json()
    d2 = second.json()
    assert d1["source"] == "hermes"
    assert d2["source"] == "hermes"
    assert "A clean cached Hermes reply." in "\n".join(d2["lines"])


def test_api_session_log_unresolved_hermes_appends_new_visible_turn(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda addr: [])
    frames = [
        "\n".join([
            "╭─ ⚕ Hermes ──────────────────╮",
            "First Hermes reply.",
            "╰──────────────────────────────╯",
        ]),
        "\n".join([
            "╭─ ⚕ Hermes ──────────────────╮",
            "Second Hermes reply.",
            "╰──────────────────────────────╯",
        ]),
    ]
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: frames[0])
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            first = await c.get("/api/session_log/%254?tools=0")
            frames[0] = frames[1]
            second = await c.get("/api/session_log/%254?tools=0")
            third = await c.get("/api/session_log/%254?tools=0")
            return first, second, third

    first, second, third = asyncio.run(_go())
    assert first.status_code == 200 and second.status_code == 200 and third.status_code == 200
    text = "\n".join(second.json()["lines"])
    assert "First Hermes reply." in text
    assert "Second Hermes reply." in text
    assert text.count("Second Hermes reply.") == 1
    assert "\n".join(third.json()["lines"]).count("Second Hermes reply.") == 1


def test_api_session_log_unresolved_hermes_keeps_user_turns(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda addr: [])
    raw = "\n".join([
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "● testing",
        "╭─ ⚕ Hermes ──────────────────╮",
        "Test received.",
        "╰──────────────────────────────╯",
    ])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    text = "\n".join(r.json()["lines"])
    assert "❯ user\ntesting" in text
    assert "● assistant\nTest received." in text
    assert "rgb:" not in text


def test_api_session_log_unresolved_hermes_drops_osc_prompt_noise(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda addr: [])
    raw = "\n".join([
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "● ]11;rgb:0b0b/0e0e/1414testing",
        "╭─ ⚕ Hermes ──────────────────╮",
        "Test received.",
        "╰──────────────────────────────╯",
    ])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    text = "\n".join(r.json()["lines"])
    assert "❯ user\ntesting" not in text
    assert "● assistant\nTest received." in text
    assert "rgb:" not in text and "]11;" not in text


def test_hermes_cache_with_star_tip_hint_is_polluted():
    """Regression: a stale hermes cache carrying the startup `✦ Tip:` hint (e.g.
    HERMES_CHECKPOINT_TIMEOUT …) must be flagged polluted so it rebuilds from the clean live
    parse — but a real reply that merely contains the word "Tip" (no ✦ bullet) is untouched."""
    appmod = importlib.import_module("app")
    polluted = [
        "● assistant",
        "✦ Tip: HERMES_CHECKPOINT_TIMEOUT (default 30s) caps filesystem checkpoint creation.",
        "❯ user", "hi", "● assistant", "Hi!",
    ]
    assert appmod._hermes_cache_polluted(polluted) is True
    clean = ["❯ user", "any tips for me?", "● assistant", "Tip: commit often — it helps."]
    assert appmod._hermes_cache_polluted(clean) is False


def test_hermes_merge_replaces_partial_assistant_turn():
    appmod = importlib.import_module("app")
    prev = ["● assistant", "A GPT walks into a shell.", ""]
    new = [
        "● assistant",
        "A GPT walks into a shell.",
        "",
        "It says, \"I'd like to make some changes.\"",
        "",
    ]
    merged = "\n".join(appmod._merge_transcript_lines(prev, new))
    assert merged.count("● assistant") == 1
    assert "A GPT walks into a shell." in merged
    assert "I'd like to make some changes" in merged


def test_hermes_merge_compacts_existing_partial_duplicates():
    appmod = importlib.import_module("app")
    prev = [
        "● assistant",
        "A GPT walks into a shell.",
        "",
        "● assistant",
        "A GPT walks into a shell.",
        "",
        "It says, \"I'd like to make some changes.\"",
        "",
    ]
    merged = "\n".join(appmod._merge_transcript_lines(prev, []))
    assert merged.count("● assistant") == 1
    assert "A GPT walks into a shell." in merged
    assert "I'd like to make some changes" in merged


def test_hermes_merge_compacts_repeated_redraw_groups():
    appmod = importlib.import_module("app")
    prev = [
        "● assistant", "Test received. What do you want to do?", "",
        "● assistant", "Nice, GPT wired in. What changes are you making?", "",
        "● assistant", "A GPT walks into a shell.", "",
        "● assistant", "Test received. What do you want to do?", "",
        "● assistant", "Nice, GPT wired in. What changes are you making?", "",
        "● assistant",
        "A GPT walks into a shell.",
        "",
        "It says, \"I'd like to make some changes.\"",
        "",
    ]
    merged = "\n".join(appmod._merge_transcript_lines(prev, []))
    assert merged.count("Test received. What do you want to do?") == 1
    assert merged.count("Nice, GPT wired in. What changes are you making?") == 1
    assert merged.count("A GPT walks into a shell.") == 1
    assert "I'd like to make some changes" in merged


def test_hermes_merge_drops_old_assistant_copy_when_user_turn_exists():
    appmod = importlib.import_module("app")
    prev = [
        "● assistant", "say hi", "",
        "● assistant", "Hi.", "",
        "❯ user", "say hi", "",
        "● assistant", "Hi.", "",
    ]
    merged = "\n".join(appmod._merge_transcript_lines(prev, []))
    assert "❯ user\nsay hi" in merged
    assert "● assistant\nsay hi" not in merged
    assert merged.count("● assistant\nHi.") == 1


def test_api_session_log_unresolved_hermes_salvages_last_recorder_reply(monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    recorder_lines = [
        "│                                           Available Tools                                                            │",
        "│      browser: browser_back, browser_click                                                                            │",
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────",
        "    A stray cat showed up at the dock every morning for a week.",
        " ",
        " ⚕ MiniMax-M3 │ 18.5K/1M │ [░░░░░░░░░░] 2% │ 1m │ ⏲ 6s │ ✓ 0s ",
        "───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────",
        " ❯ ",
    ]
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda addr: recorder_lines)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "❯")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    assert r.status_code == 200
    d = r.json()
    text = "\n".join(d["lines"])
    assert d["source"] == "hermes"
    assert "A stray cat showed up at the dock every morning for a week." in text
    assert "Available Tools" not in text and "msg=interrupt" not in text and "MiniMax" not in text


def test_hermes_recorder_salvage_ignores_startup_banner():
    appmod = importlib.import_module("app")
    raw = [
        "Welcome to Hermes Agent! Type your message or /help for commands.",
        "✦ Tip: hermes dashboard embeds the full Hermes TUI in your browser via xterm.js and a WebSocket PTY.",
        "commands.",
        "✦ Tip: HERMES_AGENT_NOTIFY_INTERVAL (default 180s) sets how",
        "often the gateway pings with progress on long turns.",
        "code_execution, computer_use, context_engine, cronjob,",
        "delegation, file, image_gen, kanban, memory, messaging,",
        "session_search, skills, terminal, todo, tts, video, video_gen,",
        " ⚕ MiniMax-M3 │ ctx -- │ [░░░░░░░░░░] -- │ 2s │ ⏲ 0s ",
    ]
    assert appmod._hermes_recorder_salvage(raw) == []


def test_hermes_recorder_salvage_ignores_spinner_status():
    appmod = importlib.import_module("app")
    raw = [
        "⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel",
        "(｡•́︿•̀｡) formulating...",
        "⚕ MiniMax-M3 · 2% · 13m",
    ]
    assert appmod._hermes_recorder_salvage(raw) == []


def test_api_session_log_unresolved_shell_still_uses_capture(monkeypatch):
    appmod = importlib.import_module("app")
    raw = "shell output\n$ ls"
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "bash"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (None, None))

    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")

    r = asyncio.run(_go())
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "capture"
    assert d["lines"] == raw.splitlines()


def test_hermes_transcript_persists_across_obs_restart(tmp_path, monkeypatch):
    """A captured Hermes transcript is written through the recorder store and recovered after an
    obs restart (RAM cache wiped) — so an idle Hermes pane no longer goes blank post-restart."""
    from observatory import config
    monkeypatch.setattr(config, "RECORDER_DIR", tmp_path / "pane_logs")
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    lines = ["● assistant", "A persisted Hermes reply.", ""]
    appmod._remember_hermes_transcript("9zz1", 7, False, lines, now=1000.0)
    assert list((tmp_path / "pane_logs" / "hermes").glob("9zz1.*.conv.json"))  # one file per session

    appmod._HERMES_TRANSCRIPT_CACHE.clear()                 # simulate the obs restart
    assert appmod._cached_hermes_transcript("9zz1", 7, False, now=1100.0) == lines
    # the 6h TTL is still enforced when recovering from disk
    assert appmod._cached_hermes_transcript("9zz1", 7, False, now=1000.0 + 7 * 3600) == []


def test_hermes_new_pane_does_not_inherit_reused_address(monkeypatch):
    """A persisted transcript is stamped with the pane's process identity and only restored on a
    match: the SAME pane survives an obs restart, but a NEW terminal reusing the address (different
    process) gets a clean slate — never a dead pane's old transcript."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: float(pid))  # deterministic token
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    reply = ["● assistant", "pane A's reply.", ""]
    appmod._remember_hermes_transcript("%7", 42, False, reply, now=1000.0)

    appmod._HERMES_TRANSCRIPT_CACHE.clear()                       # simulate obs restart
    assert appmod._cached_hermes_transcript("%7", 42, False, now=1100.0) == reply   # same pane → restored

    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    assert appmod._cached_hermes_transcript("%7", 99, False, now=1100.0) == []       # new pane @ same addr → fresh


def test_hermes_polluted_cache_is_ignored(monkeypatch):
    """A cache made from Hermes repaint history must not be replayed as chat after restart."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: 42.0)
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    polluted = []
    for _ in range(8):
        polluted.extend(["❯ user", "hi", "", "❯ user", "tell me a story", ""])
    appmod._recorder.save_hermes_transcript("%7", False, polluted, 1000.0, "42:42")

    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    assert appmod._cached_hermes_transcript("%7", 42, False, now=1100.0) == []


def test_hermes_osc_polluted_cache_is_ignored(monkeypatch):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: 42.0)
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    polluted = ["● assistant", "Initializing agent...", "", "❯ user", "testing", "", "❯ user", "]11;rgb:0b0b/", ""]
    appmod._recorder.save_hermes_transcript("%7", False, polluted, 1000.0, "42:42")

    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    assert appmod._cached_hermes_transcript("%7", 42, False, now=1100.0) == []


def test_hermes_spinner_cache_is_ignored(monkeypatch):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: 42.0)
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    spinner = ["● assistant", "(｡•́︿•̀｡) formulating...", ""]
    appmod._recorder.save_hermes_transcript("%7", False, spinner, 1000.0, "42:42")

    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    assert appmod._cached_hermes_transcript("%7", 42, False, now=1100.0) == []


def test_hermes_startup_tip_cache_is_ignored(monkeypatch):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: 42.0)
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    tip = [
        "● assistant",
        "commands.",
        "✦ Tip: HERMES_AGENT_NOTIFY_INTERVAL (default 180s) sets how",
        "often the gateway pings with progress on long turns.",
        "",
    ]
    appmod._recorder.save_hermes_transcript("%7", False, tip, 1000.0, "42:42")

    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    assert appmod._cached_hermes_transcript("%7", 42, False, now=1100.0) == []


def test_hermes_tool_list_cache_is_ignored(monkeypatch):
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: 42.0)
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    tool_list = [
        "● assistant",
        "code_execution, computer_use, context_engine, cronjob,",
        "delegation, file, image_gen, kanban, memory, messaging,",
        "session_search, skills, terminal, todo, tts, video, video_gen,",
        "",
    ]
    appmod._recorder.save_hermes_transcript("%7", False, tool_list, 1000.0, "42:42")

    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    assert appmod._cached_hermes_transcript("%7", 42, False, now=1100.0) == []


def test_hermes_merge_collapses_scrolled_tail_duplicate():
    """A reply whose top scrolled off (only its TAIL is visible) must collapse into the fuller turn,
    not be re-added — that duplicated the reply AND the following user message ('showed my msg twice')."""
    appmod = importlib.import_module("app")
    maren = ("want me to keep going with maren, or do you want a different story? horror, sci-fi, "
             "kids' bedtime, whatever you're in the mood for.")
    dup = ["● assistant", "e next, all the way down to the end.", "", maren, "",
           "❯ user", "make small hello world py", "",
           "● assistant", maren, "",                      # same reply, tail-only (scrolled)
           "❯ user", "make small hello world py", ""]      # dragged-along duplicate
    out = "\n".join(appmod._flatten_turns(appmod._compact_turns(appmod._transcript_turns(dup))))
    assert out.count("make small hello world py") == 1
    assert out.count("want me to keep going with maren") == 1


def test_compact_turns_keeps_a_real_reply_that_matches_the_prompt():
    """A genuine short reply must survive even when its text equals a user prompt's.

    The prompt-echo drop is a HERMES repaint rule; when it was extracted into the shared merge it
    went cross-cutting and deleted real replies on every other kind — opencode answering "hi" to
    the prompt "hi" rendered as a user turn with NO reply. It is opt-in now, so the default (every
    non-hermes history kind) keeps both turns, and hermes still drops the echo when it asks to."""
    appmod = importlib.import_module("app")
    convo = ["❯ user", "hi", "", "● assistant", "hi", "",
             "❯ user", "how your doing", "", "● assistant", "doing well, ready to help", ""]
    turns = appmod._transcript_turns(convo)

    kept = appmod._compact_turns(turns)                       # default: generic history kinds
    assert kept == [["❯ user", "hi"], ["● assistant", "hi"],
                    ["❯ user", "how your doing"], ["● assistant", "doing well, ready to help"]]

    dropped = appmod._compact_turns(turns, drop_prompt_echo=True)   # hermes keeps its old rule
    assert ["● assistant", "hi"] not in dropped


def test_compact_turns_distinct_provider_ids_keep_identical_replies():
    """The live OpenCode shape: the same prompt and byte-identical reply happen twice, but each
    assistant turn has its own durable provider id. Text can never overrule that identity."""
    appmod = importlib.import_module("app")
    convo = ["❯ user", "hi", "", "● assistant", "hey", "",
             "❯ user", "tell me a long story about a lighthouse", "",
             "● assistant", "the keeper story", "",
             "❯ user", "hi", "", "● assistant", "hey", "",
             "❯ user", "tell me a long story about a lighthouse", "",
             "● assistant", "the three o'clock story", ""]
    meta = [
        {"source": "observatory_sendbox", "input_seq": 1},
        {"source": "provider_opencode", "input_seq": 0},
        {"source": "observatory_sendbox", "input_seq": 2},
        {"source": "provider_opencode", "input_seq": 1},
        {"source": "direct_terminal", "input_seq": 3},
        {"source": "provider_opencode", "input_seq": 2},
        {"source": "direct_terminal", "input_seq": 4},
        {"source": "provider_opencode", "input_seq": 3},
    ]
    stats = {}
    kept = appmod._compact_turns(appmod._transcript_turns(convo), turn_meta=meta,
                                 suppression_stats=stats)
    assert len(kept) == 8
    assert [turn[1] for turn in kept] == ["hi", "hey",
                                          "tell me a long story about a lighthouse",
                                          "the keeper story", "hi", "hey",
                                          "tell me a long story about a lighthouse",
                                          "the three o'clock story"]
    assert stats.get("count", 0) == 0


def test_compact_turns_keeps_screen_repaint_protection_inside_one_prompt():
    """Two identity-less compatible assistant renders under ONE prompt are still one reply, and
    the caller receives the suppression count/reason needed for the operator payload."""
    appmod = importlib.import_module("app")
    convo = ["❯ user", "one prompt", "",
             "● assistant", "same reply", "",
             "● assistant", "same   reply", ""]
    stats = {}
    kept = appmod._compact_turns(appmod._transcript_turns(convo), turn_meta=[{}, {}, {}],
                                 suppression_stats=stats)
    assert len(kept) == 2
    assert stats == {"count": 1, "reasons": {"repaint_compaction": 1}}


def test_compact_turns_never_crosses_an_intervening_user_turn_without_provenance():
    """Even an older screen-swept store with no ids keeps a genuine repeated reply when another
    user turn separates it. Structural prompt ownership is enough; text is not."""
    appmod = importlib.import_module("app")
    convo = ["❯ user", "same question", "", "● assistant", "same answer", "",
             "❯ user", "different question", "", "● assistant", "different answer", "",
             "❯ user", "same question", "", "● assistant", "same answer", ""]
    turns = appmod._transcript_turns(convo)
    stats = {}
    kept = appmod._compact_turns(turns, turn_meta=[{} for _ in turns], suppression_stats=stats)
    assert kept == turns
    assert stats.get("count", 0) == 0


def test_hermes_cache_polluted_rejects_startup_double_line_border():
    """A stale pre-fix cache of the Hermes startup screen (only the ╔══╗/╚══╝ version-box
    border survived the token filters) must be rejected, so it isn't served when the live
    screen is bare."""
    appmod = importlib.import_module("app")
    stale = [
        "╔══════════════════════════╗",
        "╚══════════════════════════╝",
        "/.well-known/skills/index.json — the skills hub discovers them",
        "automatically.",
    ]
    assert appmod._hermes_cache_polluted(stale) is True


def test_hermes_cache_keeps_real_reply_mentioning_skills():
    """'filter on start only': a REAL cached reply that legitimately mentions skills /
    .well-known must NOT be treated as polluted — only the startup banner's double-line
    border (never real prose) triggers rejection."""
    appmod = importlib.import_module("app")
    real = [
        "❯ user", "how do website skills work", "",
        "● assistant",
        "See /.well-known/skills/index.json — the skills hub discovers them automatically.",
        "",
    ]
    assert appmod._hermes_cache_polluted(real) is False


def test_codex_on_startup_banner_serves_stored_chat_not_raw(monkeypatch):
    """A codex (history-kind) pane whose welcome banner still trips is_startup_screen must serve its
    CLEAN stored chat_history — NOT raw-dump the banner+chrome. Regression for 'just said hi' showing
    the raw '>_ OpenAI Codex / YOLO mode / • Working' screen even though clean turns were stored."""
    import importlib
    appmod = importlib.import_module("app")
    raw = ">_ OpenAI Codex (v0.142.2)\n  permissions: YOLO mode   /model to change\n› hi\n• Working (2s)"
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "codex"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "codex"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: True)
    monkeypatch.setattr(importlib.import_module("api.pane_live"), "_convo_from_history",   # A11: owns the lane
                        lambda addr: ["❯ user", "hi", "", "● assistant", "Hi.", ""])
    import httpx
    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")
    d = asyncio.run(_go()).json()
    assert d["source"] == "codex"
    blob = "\n".join(d["lines"])
    assert "Hi." in blob
    for chrome in ("OpenAI Codex", "YOLO mode", "/model to change", "Working", "› hi"):
        assert chrome not in blob, f"raw chrome leaked: {chrome!r}"


def test_codex_on_startup_banner_no_stored_is_pending_not_raw(monkeypatch):
    """A FRESH codex pane on its welcome banner with NO stored turns yet → a clean empty placeholder,
    never the raw banner."""
    import importlib
    appmod = importlib.import_module("app")
    raw = ">_ OpenAI Codex (v0.142.2)\n  permissions: YOLO mode   /model to change\n› hi"
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "codex"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "codex"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: True)
    # A11: the session-log lane lives in api/pane_live.py — patch it THERE (`app._convo_from_history`
    # is only a re-export, so a patch on it would leave the handler calling the real helper).
    monkeypatch.setattr(importlib.import_module("api.pane_live"), "_convo_from_history", lambda addr: [])
    import httpx
    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")
    d = asyncio.run(_go()).json()
    assert d["source"] == "pending" and d["lines"] == []
    assert "OpenAI Codex" not in "\n".join(d["lines"])
