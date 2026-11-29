"""test_recorder_api.py — /api/session_log recorder fallbacks + recordings endpoints (§14).

The recorder store is pointed at tmp_path; the live pane is faked exactly as
test_session_history.py fakes captures (monkeypatch holo_terminal + transcript_mod).

Covers (§7d/§7e): resolved-but-empty JSONL -> recorder serve (source "pty" always, F-C);
unresolved agent -> recorder before "pending"; dead-pane interception (agent + shell);
raw fallback "recorded-raw"; live non-agent RAM path unchanged; /api/recordings;
/recordings/{sid}; and the RECORDER_ENABLED=0 endpoint-as-today assertion.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest

from observatory import config, transcript
from recorder import store


@pytest.fixture
def recdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs"
    monkeypatch.setattr(config, "RECORDER_DIR", d)
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    store._reset_state()
    yield d
    store._reset_state()


def _httpx_or_skip():
    try:
        import httpx  # noqa: F401
        return httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")


def _get(appmod, path):
    httpx = _httpx_or_skip()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path)

    return asyncio.run(_go())


def _seed_recording(sid, text_lines, kind="claude"):
    """Write a real open recording for `sid` via the store (two-pass so it's a delta-append)."""
    pane = {"pane_id": sid, "agent_kind": kind, "command": kind, "session": f"{kind}-pane",
            "cwd": "", "created_at": ""}
    store.sync([pane], {sid: "\n".join(text_lines)}, now=1.0)


# ---- blank/empty screen + a recording -> recorder serve (source "pty") ------

def test_blank_screen_serves_recorder_pty(recdir, monkeypatch):
    # Phase E: an agent pane whose live SCREEN parses to nothing (blank), but the observatory recorder
    # has captured the conversation, serves the recording (honest "pty" badge) — not a blank panel.
    appmod = importlib.import_module("app")
    _seed_recording("%4", ["❯ user", "do the thing", "", "● assistant", "doing it now", ""])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "")   # blank screen
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "claude"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "claude"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    r = _get(appmod, "/api/session_log/%254")
    assert r.status_code == 200
    d = r.json()
    assert d["source"] == "pty"   # parsed recorder output keeps the honest "pty" badge
    assert "doing it now" in d["lines"]


# ---- §7d.2: unresolved AGENT pane -> recorder BEFORE "pending" --------------

def test_unresolved_agent_serves_recorder_before_pending(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    _seed_recording("%4", ["❯ user", "earlier question", "", "● assistant", "earlier answer", ""])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "codex"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "codex"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    r = _get(appmod, "/api/session_log/%254")
    d = r.json()
    assert d["source"] == "pty"
    assert "earlier answer" in d["lines"]


def test_unresolved_agent_no_recording_still_pending(recdir, monkeypatch):
    """No recorder content -> the existing empty "pending" return is preserved (regression)."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.holo_terminal, "capture",
                        lambda *a, **k: "Working... esc to interrupt\n╭─ chrome ─╮")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%9", "pane_id": "%9", "command": "codex"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "codex"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    r = _get(appmod, "/api/session_log/%259")
    d = r.json()
    assert d["source"] == "pending"
    assert d["lines"] == []


def test_unresolved_hermes_does_not_parse_repaint_recorder_before_pending(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    _seed_recording("%h", ["❯ user", "hello hermes", "", "● assistant", "still here after restart", ""],
                    kind="hermes")
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "❯")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%h", "pane_id": "%h", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    r = _get(appmod, "/api/session_log/%25h?tools=0")
    d = r.json()
    assert d["source"] == "pending"
    assert d["lines"] == []


def test_unresolved_hermes_keeps_short_cache_over_recorder(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    monkeypatch.setattr(appmod.transcript_mod, "_proc_start_time", lambda pid: 123.0)
    now = appmod._now().timestamp()
    appmod._remember_hermes_transcript("%h", 42, False, ["❯ user", "short", ""], now=now)
    _seed_recording("%h", ["❯ user", "hello hermes", "", "● assistant", "longer recorder answer", ""],
                    kind="hermes")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()

    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "❯")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%h", "pane_id": "%h", "command": "hermes"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "hermes"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    r = _get(appmod, "/api/session_log/%25h?tools=0")
    d = r.json()
    assert d["source"] == "hermes"
    assert "short" in d["lines"]
    assert "longer recorder answer" not in d["lines"]


# ---- §7d.3: dead non-agent pane (empty RAM) -> recorder serve --------------

def test_dead_shell_pane_serves_recorder(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    _seed_recording("%7", ["$ ls", "file_a  file_b", "$ echo done", "done"], kind="bash")
    # dead pane: blank screen, no RAM tail, non-agent
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: None)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (None, None))
    monkeypatch.setattr(appmod._session_store, "tail", lambda addr: [])

    r = _get(appmod, "/api/session_log/%257")
    d = r.json()
    # shell output has no ❯/● markers -> the parser returns nothing -> raw fallback.
    assert d["source"] == "recorded-raw"
    assert "done" in d["lines"]


def test_raw_fallback_label(recdir, monkeypatch):
    """A recording the pty parser can't turn into bubbles serves source="recorded-raw"."""
    appmod = importlib.import_module("app")
    _seed_recording("%8", ["plain log line 1", "plain log line 2"], kind="bash")
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: None)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (None, None))
    monkeypatch.setattr(appmod._session_store, "tail", lambda addr: [])

    r = _get(appmod, "/api/session_log/%258")
    d = r.json()
    assert d["source"] == "recorded-raw"
    assert d["lines"] == ["plain log line 1", "plain log line 2"]


# ---- live non-agent RAM path UNCHANGED (regression) ------------------------

def test_live_shell_with_ram_unchanged(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    raw = "shell output\n$ ls"
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "bash"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (None, None))

    r = _get(appmod, "/api/session_log/%254")
    d = r.json()
    assert d["source"] == "capture"
    assert d["lines"] == raw.splitlines()


# ---- /api/recordings + /recordings/{sid} -----------------------------------

def test_api_recordings_lists_newest_first(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    _seed_recording("%a", ["one"], kind="claude")
    # bump first_seen ordering by registering a second later
    pane = {"pane_id": "%b", "agent_kind": "codex", "command": "codex", "session": "p2",
            "cwd": "", "created_at": ""}
    store.sync([pane], {"%b": "two"}, now=99.0)

    r = _get(appmod, "/api/recordings")
    d = r.json()
    assert d["total"] == 2
    sids = [row["sid"] for row in d["recordings"]]
    assert sids[0] == "%b"   # newest first_seen first
    assert set(sids) == {"%a", "%b"}
    assert all(row["open"] is True for row in d["recordings"])


def test_recording_page_renders(recdir, monkeypatch):
    appmod = importlib.import_module("app")
    _seed_recording("%c", ["❯ user", "hello", "", "● assistant", "world", ""])
    httpx = _httpx_or_skip()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/recordings/%25c")

    r = asyncio.run(_go())
    assert r.status_code == 200
    assert "world" in r.text


def test_crash_metadata_and_tail_are_visible_in_api_and_recording_page(recdir):
    appmod = importlib.import_module("app")
    _seed_recording("crash123", [
        "Kimi boot", "Error: EMFILE: too many open files, watch '/srv/example/repo'",
    ], kind="kimi")
    store.sync([], {}, now=2.0)
    store.sync([], {}, now=3.0)

    payload = _get(appmod, "/api/recordings").json()
    row = next(item for item in payload["recordings"] if item["sid"] == "crash123")
    assert row["state"] == "crashed"
    assert row["recorder_tail_pointer"] == "closed/crash123.log"
    assert "EMFILE" in "\n".join(row["crash_tail"])

    page = _get(appmod, "/recordings/crash123")
    assert page.status_code == 200
    assert "CRASHED" in page.text and "Unexpected process exit" in page.text
    assert "EMFILE" in page.text and "closed/crash123.log" in page.text


def test_recording_page_404_when_missing(recdir):
    appmod = importlib.import_module("app")
    httpx = _httpx_or_skip()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/recordings/nope-no-such-sid")

    r = asyncio.run(_go())
    assert r.status_code == 404


# ---- RECORDER_ENABLED=0 -> endpoint exactly as today (no recorder serve) ---

def test_disabled_endpoint_behaves_as_today(recdir, monkeypatch):
    """Even with a recording on disk, RECORDER_ENABLED=0 means tail_lines returns [] so the
    endpoint returns the pre-feature "pending" for an unresolved agent (recorder is invisible)."""
    appmod = importlib.import_module("app")
    _seed_recording("%4", ["❯ user", "x", "", "● assistant", "y", ""])   # written while on
    monkeypatch.setattr(config, "RECORDER_ENABLED", False)               # now switch off
    monkeypatch.setattr(appmod.holo_terminal, "capture",
                        lambda *a, **k: "Working...\n╭─ chrome ─╮")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "codex"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "codex"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)

    r = _get(appmod, "/api/session_log/%254")
    d = r.json()
    assert d["source"] == "pending"   # recorder serve is bypassed entirely
    assert d["lines"] == []
    # the recordings endpoint is also empty when disabled
    assert _get(appmod, "/api/recordings").json()["total"] == 0


def test_history_kind_skips_RAW_recorder_fallback(recdir, monkeypatch):
    """Regression (claude raw-dump after restart): a history kind (claude/codex/opencode) with no
    stored chat and an UNPARSEABLE recording must return a clean 'pending' placeholder, NEVER the raw
    'recorded-raw' scrollback (the mangled welcome box + ANSI artifacts). The PARSED recorder still
    serves — only the raw fallback is suppressed for history kinds."""
    import importlib, asyncio
    appmod = importlib.import_module("app")
    # mangled, unparseable claude screen (welcome box + ANSI garbage) → pty_transcript.parse → []
    raw = "78[>0q Claude Code v2.1.193 Opus 4.8 Claude Pro\nfor agents(B(B(B(B\nauto mode on (shift+tab to cycle)"
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: raw)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 42)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "%4", "pane_id": "%4", "command": "claude"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (42, "claude"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)
    # A11: patch the OWNER (api/pane_live.py) — `app._convo_from_history` is only a re-export.
    monkeypatch.setattr(importlib.import_module("api.pane_live"), "_convo_from_history", lambda addr: [])
    # the recorder has only the same mangled raw → parse empty → would be "recorded-raw"
    monkeypatch.setattr(appmod._recorder, "tail_lines", lambda a: raw.splitlines())
    import httpx
    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/%254?tools=0")
    d = asyncio.run(_go()).json()
    assert d["source"] == "pending" and d["lines"] == []
    assert "Claude Code" not in "\n".join(d["lines"]) and "(B(B" not in "\n".join(d["lines"])
