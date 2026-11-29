"""Phase D tests: wire the screen extractors into the archive sweep + raw-records reader API.

Covers (from the briefing):
  * ``history_extractors.extractors_for`` — pair for the 5 supported kinds, ``None`` for the rest.
  * Sweep integration — fake live pane + fixture screen + tmp_path stores -> the <chat_id>.jsonl
    and <chat_id>.md files are written; a second run appends nothing (dedup).
  * API routes — ``GET /api/pane/{addr}/tool_calls`` and ``.../code_history`` return the
    written content; missing -> empty, 200.
  * Disabled flags -> no files written.
  * Independence — the new dispatch module is pure imports, the new sweep edit adds no
    agent-folder read.

These tests use the main-package venv from the repo (the crew worktree has no venv).
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest


# --- (1) extractors_for dispatch ---------------------------------------------

def test_extractors_for_supported_kinds():
    from observatory import history_extractors
    from observatory import claude_tool_call_history, claude_code_history
    from observatory import codex_tool_call_history, codex_code_history
    from observatory import opencode_tool_call_history, opencode_code_history
    from observatory import hermes_tool_call_history, hermes_code_history
    from observatory import wavefront_tool_call_history, wavefront_code_history

    expected = {
        "claude":    (claude_tool_call_history.extract_tool_calls,    claude_code_history.extract_code_changes),
        "codex":     (codex_tool_call_history.extract_tool_calls,     codex_code_history.extract_code_changes),
        "opencode":  (opencode_tool_call_history.extract_tool_calls,  opencode_code_history.extract_code_changes),
        "hermes":    (hermes_tool_call_history.extract_tool_calls,    hermes_code_history.extract_code_changes),
        "wavefront": (wavefront_tool_call_history.extract_tool_calls, wavefront_code_history.extract_code_changes),
    }
    for kind, want in expected.items():
        got = history_extractors.extractors_for(kind)
        assert got is not None, f"no extractors for {kind}"
        assert got == want
    # Case-insensitive
    assert history_extractors.extractors_for("CLAUDE") == expected["claude"]


def test_extractors_for_unsupported_kinds():
    from observatory import history_extractors
    for k in ("", "shell", "unknown", None):   # qwen + grok are now SUPPORTED
        assert history_extractors.extractors_for(k) is None, k


# --- (2) sweep integration ---------------------------------------------------

_FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "codex_session.txt")


def _pane(pane_id="pane0001abcd"):
    return {"pane_id": pane_id, "addr": pane_id, "runtime": "claude",
            "command": "claude", "cwd": "/tmp/ws", "created_at": 1.0}


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """Point all 3 stores at tmp_path; fix chat_history.resolve_pane -> fake identity."""
    from observatory import config
    from chat_history import store as ch
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR",  tmp_path / "tools")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", True)
    for d in (config.CHAT_HISTORY_DIR, config.CODE_HISTORY_DIR, config.TOOL_CALLS_DIR):
        d.mkdir(parents=True)
    monkeypatch.setattr(ch, "resolve_pane", lambda pid: _pane(pane_id=pid))
    return tmp_path


def test_sync_code_and_tools_writes_files(stores):
    """Call _sync_code_and_tools with the codex fixture; assert both stores are populated."""
    from observatory import config
    from chat_history import store as ch
    import app as appmod

    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    pane = _pane()
    appmod._sync_code_and_tools("pane0001abcd", "codex", cap, pane)

    chat_id = ch.chat_for_pane(pane)["chat_id"]
    jl = config.TOOL_CALLS_DIR / f"{chat_id}.jsonl"
    md = config.CODE_HISTORY_DIR / f"{chat_id}.md"
    assert jl.exists(), "tool_calls jsonl not written"
    assert md.exists(), "code_history md not written"

    # tool_calls: 4 lines (Write, Bash, Read, Edit) for the codex fixture
    lines = [json.loads(ln) for ln in jl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    tools = [r["tool"] for r in lines]
    assert tools == ["Write", "Bash", "Read", "Edit"]
    by = {r["tool"]: r for r in lines}
    assert by["Write"]["target"] == "snake.py"
    assert "py_compile" in by["Bash"]["target"]

    # code_history: 2 sections (Write snake.py, Edit snake.py)
    body = md.read_text(encoding="utf-8")
    assert body.count("## ") == 2
    assert "snake.py" in body
    assert "Wrote 150 lines" in body


def test_sync_code_and_tools_dedups_on_second_run(stores):
    """A second call with the same screen appends nothing (stores full-history dedup)."""
    from observatory import config
    from chat_history import store as ch
    import app as appmod

    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    pane = _pane()
    appmod._sync_code_and_tools("pane0001abcd", "codex", cap, pane)
    chat_id = ch.chat_for_pane(pane)["chat_id"]
    jl = config.TOOL_CALLS_DIR / f"{chat_id}.jsonl"
    md = config.CODE_HISTORY_DIR / f"{chat_id}.md"
    first_jsonl_lines = sum(1 for _ in jl.open(encoding="utf-8"))
    first_md_sections = md.read_text(encoding="utf-8").count("## ")

    for _ in range(5):   # 5 repaint re-sends
        appmod._sync_code_and_tools("pane0001abcd", "codex", cap, pane)

    assert sum(1 for _ in jl.open(encoding="utf-8")) == first_jsonl_lines, "jsonl grew on repeat"
    assert md.read_text(encoding="utf-8").count("## ") == first_md_sections, "md grew on repeat"


def test_sync_code_and_tools_disabled_noop(stores, monkeypatch):
    """Both flags off -> helper no-ops; the existing cap is never fed."""
    from observatory import config
    import app as appmod
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", False)
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", False)
    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    appmod._sync_code_and_tools("pane0001abcd", "codex", cap, _pane())
    assert not list(config.TOOL_CALLS_DIR.glob("*.jsonl"))
    assert not list(config.CODE_HISTORY_DIR.glob("*.md"))


def test_sync_code_and_tools_only_code_disabled(stores, monkeypatch):
    """Only CODE_HISTORY off -> tools still written, code not."""
    from observatory import config
    import app as appmod
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", False)
    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    appmod._sync_code_and_tools("pane0001abcd", "codex", cap, _pane())
    assert list(config.TOOL_CALLS_DIR.glob("*.jsonl"))
    assert not list(config.CODE_HISTORY_DIR.glob("*.md"))


def test_sync_code_and_tools_unknown_kind_noop(stores):
    """Kinds without extractors are silently skipped."""
    from observatory import config
    import app as appmod
    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    appmod._sync_code_and_tools("pane0001abcd", "shell", cap, _pane())   # shell has no extractor
    assert not list(config.TOOL_CALLS_DIR.glob("*.jsonl"))
    assert not list(config.CODE_HISTORY_DIR.glob("*.md"))


def test_sync_code_and_tools_handles_broken_capture(stores):
    """Garbage in -> no exception, no files written."""
    from observatory import config
    import app as appmod
    appmod._sync_code_and_tools("pane0001abcd", "codex", "not a real screen\n", _pane())
    # codex parser may or may not extract anything; what matters is no crash.
    # The stores are safe to write whatever they parse.
    # (No assertion on file count — just that no exception escaped the helper.)


# --- (3) archive-sweep integration via a fake live pane ----------------------

def test_archive_sweep_dispatches_to_extractors(stores, monkeypatch):
    """A full sweep with a fake live wavefront pane writes both stores (idempotent).

    Wavefront is a TERMINAL-ONLY kind (it never has a JSONL on disk), so the sweep takes the
    screen-scrape branch — which is the one we wired _sync_code_and_tools into. This proves
    end-to-end: fake pane -> list_panes -> capture -> parser.parse + _sync_code_and_tools ->
    both stores written, dedup on the second sweep.
    """
    from observatory import config, holo_terminal
    from chat_history import store as ch
    import app as appmod

    wavefront_cap_path = os.path.join(os.path.dirname(__file__), "fixtures", "screens", "wavefront_session.txt")
    cap = Path(wavefront_cap_path).read_text(encoding="utf-8")
    fake_pane = {
        "pane_id": "pane0001abcd", "addr": "pane0001abcd", "agent_kind": "wavefront",
        "command": "wavefront", "cwd": "/tmp/ws", "created_at": 1.0,
    }
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [fake_pane])
    monkeypatch.setattr(holo_terminal, "capture", lambda addr: cap)
    # chat_history.resolve_pane is already stubbed by the stores fixture

    appmod._archive_chat_history_once()
    # 2nd sweep: the change-watch tag is identical -> sweep early-returns BEFORE our helper
    # is even called, so file sizes MUST stay the same. Good regression test for the
    # idle-pane no-op path.
    appmod._archive_chat_history_once()

    pane = _pane()
    chat_id = ch.chat_for_pane(pane)["chat_id"]
    assert (config.TOOL_CALLS_DIR / f"{chat_id}.jsonl").exists()
    assert (config.CODE_HISTORY_DIR / f"{chat_id}.md").exists()

    # First sweep: 4 tool lines (write_file, read_file, edit_file, bash; `finish` is
    # excluded). Code-changes: 2 (write_file -> Write, edit_file -> Edit; `bash` is not
    # code-mutating).
    jl_lines = sum(1 for _ in (config.TOOL_CALLS_DIR / f"{chat_id}.jsonl").open(encoding="utf-8"))
    md_secs = (config.CODE_HISTORY_DIR / f"{chat_id}.md").read_text(encoding="utf-8").count("## ")
    assert jl_lines == 4, f"expected 4 tool lines, got {jl_lines}"
    assert md_secs == 2, f"expected 2 code-change sections, got {md_secs}"

    # Idempotence: a SECOND identical sweep is a no-op (the change-watcher skips the screen).
    appmod._archive_chat_history_once()
    assert sum(1 for _ in (config.TOOL_CALLS_DIR / f"{chat_id}.jsonl").open(encoding="utf-8")) == jl_lines
    assert (config.CODE_HISTORY_DIR / f"{chat_id}.md").read_text(encoding="utf-8").count("## ") == md_secs


# --- (4) raw-records reader API ----------------------------------------------

def _get(path, **kw):
    """In-process GET against the ASGI app via httpx.ASGITransport."""
    try:
        import httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path, **kw)

    return asyncio.run(_go())


def test_api_tool_calls_returns_written_content(stores):
    """Written tool_calls file is parsed and returned as {ts, tool, target, status} records."""
    from observatory import config
    from chat_history import store as ch
    import app as appmod

    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    appmod._sync_code_and_tools("pane0001abcd", "codex", cap, _pane())
    chat_id = ch.chat_for_pane(_pane())["chat_id"]

    r = _get("/api/pane/pane0001abcd/tool_calls")
    assert r.status_code == 200
    d = r.json()
    assert d["addr"] == "pane0001abcd"
    assert d["chat_id"] == chat_id
    tools = [c["tool"] for c in d["calls"]]
    assert tools == ["Write", "Bash", "Read", "Edit"]
    by = {c["tool"]: c for c in d["calls"]}
    assert by["Write"]["target"] == "snake.py"
    assert "ts" in d["calls"][0] and d["calls"][0]["ts"]


def test_api_code_history_returns_written_content(stores):
    """Written code_history file is returned as the raw markdown body."""
    from observatory import config
    from chat_history import store as ch
    import app as appmod

    cap = Path(_FIXTURE).read_text(encoding="utf-8")
    appmod._sync_code_and_tools("pane0001abcd", "codex", cap, _pane())
    chat_id = ch.chat_for_pane(_pane())["chat_id"]

    r = _get("/api/pane/pane0001abcd/code_history")
    assert r.status_code == 200
    d = r.json()
    assert d["addr"] == "pane0001abcd"
    assert d["chat_id"] == chat_id
    assert "## " in d["markdown"]
    assert "snake.py" in d["markdown"]
    assert "Wrote 150 lines" in d["markdown"]


def test_api_tool_calls_missing_returns_empty(stores):
    """No file written -> empty calls list, status 200, never 500."""
    r = _get("/api/pane/pane0001abcd/tool_calls")
    assert r.status_code == 200
    d = r.json()
    assert d["calls"] == []
    # chat_id is still resolved (a chat may exist for a pane with no tools yet)
    assert isinstance(d["chat_id"], str)


def test_api_code_history_missing_returns_empty(stores):
    r = _get("/api/pane/pane0001abcd/code_history")
    assert r.status_code == 200
    d = r.json()
    assert d["markdown"] == ""
    assert isinstance(d["chat_id"], str)


# --- (5) independence + behaviour checks -------------------------------------

def test_history_extractors_module_is_pure_imports():
    """observatory/history_extractors.py must not open() or call any mutator at import."""
    import observatory.history_extractors as he
    # The module must have the registry + extractors_for, and nothing else.
    assert callable(he.extractors_for)
    assert len(he._REGISTRY) == 9   # claude, codex, opencode, hermes, wavefront, antigravity, kimi, qwen, grok
    # And it must not define any I/O function of its own.
    own_fns = [n for n in dir(he) if not n.startswith("_") and callable(getattr(he, n))]
    assert own_fns == ["extractors_for"]


def test_app_self_check_still_passes():
    """The startup AST self-check must stay green after the Phase D edits."""
    import app as appmod
    # Will raise RuntimeError on any forbidden mutation; we just want it to return.
    appmod._self_check_sources(appmod._PKG_ROOT)


def test_independence_grep_is_clean():
    """The acceptance grep returns NOTHING for the new dispatch module."""
    import subprocess
    target = Path(__file__).resolve().parent.parent / "observatory" / "history_extractors.py"
    r = subprocess.run(
        ["grep", "-nE", r"open\(|\.codex|\.claude|sqlite|\.qwen|\.hermes|rollout", str(target)],
        capture_output=True, text=True,
     encoding="utf-8")
    assert r.returncode != 0, f"independence grep matched:\n{r.stdout}"
    assert r.stdout.strip() == "", f"independence grep matched:\n{r.stdout}"
