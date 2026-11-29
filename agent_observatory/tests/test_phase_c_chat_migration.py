"""Phase C migration tests — sweep now reads the SCREEN for claude / codex / opencode.

Covers (from the briefing):

* Each of the three Phase C kinds (`claude`, `codex`, `opencode`) is archived from its
  rendered terminal (the dedicated screen parser: ``claude_transcript``,
  ``codex_transcript``, ``opencode_screen``) — the resulting chat_history file contains
  the recovered assistant prose.
* The sweep DOES NOT call ``transcript_mod.resolve`` / ``read_tail`` for any of the three
  — monkeypatched to raise if called, proving the durable branch is gone.
* Each pane's ``_sync_code_and_tools`` (Phase D) still runs — the tool_calls + code_history
  stores are populated for each kind whose fixture contains recognisable tools / changes.
* Repeated sweeps are idempotent (hash-dedupe on the captured screen).
* Self-check remains green after the app.py edit.

These tests use the main-package venv from the repo (the crew worktree has no venv).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


_CLAUDE_FIX = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "claude_session.txt"
)
_CODEX_FIX = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "codex_session.txt"
)
_OPENCODE_FIX = os.path.join(
    os.path.dirname(__file__), "fixtures", "screens", "opencode_chat_session.txt"
)


# --- helpers -----------------------------------------------------------------

def _pane(pane_id, runtime, command):
    return {
        "pane_id": pane_id, "addr": pane_id, "agent_kind": runtime,
        "command": command, "cwd": "/tmp/ws", "created_at": 1.0,
    }


def _install_durable_guards(appmod, monkeypatch):
    """Phase E: the durable readers were DELETED. ``transcript_mod`` has no ``resolve`` / ``read_tail``
    anymore (and ``opencode_transcript`` is gone), so the sweep CANNOT read ``~/.claude`` /
    ``~/.codex`` / opencode SQLite — a structural guarantee, stronger than a raise-on-call trap. We
    assert the functions are absent and return an empty call log so callers' "no calls" checks hold."""
    assert not hasattr(appmod.transcript_mod, "resolve"), "transcript_mod.resolve still exists (E)"
    assert not hasattr(appmod.transcript_mod, "read_tail"), "transcript_mod.read_tail still exists (E)"
    return {"resolve": [], "read_tail": []}


@pytest.fixture
def stores(tmp_path, monkeypatch):
    """Point chat/tool/code stores at tmp_path; identity stub; reset the per-pane
    change-watcher so each test runs the sweep fresh (the watcher lives at module
    scope in ``app._archive_watch`` and would otherwise dedupe the second test to
    a no-op against the first)."""
    from observatory import config
    from chat_history import store as ch
    import app as appmod
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR",  tmp_path / "tools")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", True)
    for d in (config.CHAT_HISTORY_DIR, config.CODE_HISTORY_DIR, config.TOOL_CALLS_DIR):
        d.mkdir(parents=True)
    monkeypatch.setattr(ch, "resolve_pane",
                        lambda pid: _pane(pid, runtime="unknown", command="x"))
    from runtime import loops as loopsmod   # A4: the sweep + its watch dict live here now
    loopsmod._archive_watch.clear()      # per-pane change-watch state from prior tests
    return tmp_path


# --- (1) all three migrated kinds archive from screen ------------------------

def _sweep_three_kinds(stores, monkeypatch):
    """Wire 3 fake live panes (claude/codex/opencode) with the chat fixtures; run the
    sweep. Returns the (chat, tools, code) dirs."""
    from observatory import holo_terminal
    import app as appmod

    caps = {
        "pane_claude":    Path(_CLAUDE_FIX).read_text(encoding="utf-8"),
        "pane_codex":     Path(_CODEX_FIX).read_text(encoding="utf-8"),
        "pane_opencode":  Path(_OPENCODE_FIX).read_text(encoding="utf-8"),
    }
    panes = [
        _pane("pane_claude",   "claude",   "claude"),
        _pane("pane_codex",    "codex",    "codex"),
        _pane("pane_opencode", "opencode", "opencode"),
    ]
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: panes)
    monkeypatch.setattr(holo_terminal, "capture",          lambda addr: caps[addr])
    monkeypatch.setattr(holo_terminal, "pane_pid",         lambda addr: 4242)

    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS",
                        ("claude", "codex", "opencode"))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES",
                        ("claude", "codex", "opencode"))

    _install_durable_guards(appmod, monkeypatch)

    # A live pane is swept repeatedly over one screen (every ~8 s), and the store deliberately
    # holds a terminal-side user turn until it survives a re-render — deferring its reply with it
    # so the two land in order (chat_history.store._DIRECT_CONFIRM_SWEEPS). A single sweep models
    # a cadence no pane has ever had, and would show an empty store for a screen that is fine.
    from runtime import loops as _loops
    for _ in range(3):
        _loops._archive_watch.clear()
        appmod._archive_chat_history_once()
    return caps, appmod


def test_sweep_writes_three_chat_files_one_per_pane(stores, monkeypatch):
    """Each of claude / codex / opencode produces a chat_history file."""
    from observatory import config
    _sweep_three_kinds(stores, monkeypatch)
    files = sorted(config.CHAT_HISTORY_DIR.glob("chat_*.md"))
    assert len(files) == 3, f"expected 3 chat files (one per kind), got {len(files)}: {files}"


def test_sweep_recovers_claude_assistant_prose(stores, monkeypatch):
    """The claude fixture's last assistant turn is recovered verbatim."""
    from observatory import config
    _sweep_three_kinds(stores, monkeypatch)
    bodies = [f.read_text(encoding="utf-8").lower()
              for f in config.CHAT_HISTORY_DIR.glob("chat_*.md")]
    # The claude fixture's closing reply (after Edit on snake.py):
    # "The game is ready. Run it with python3 snake.py — arrow keys or WASD to steer."
    assert any("the game is ready" in b and "arrow keys" in b for b in bodies), \
        "claude assistant prose not recovered"


def test_sweep_recovers_codex_assistant_prose(stores, monkeypatch):
    """The codex fixture's assistant prose (the snake-game explanation) is recovered."""
    from observatory import config
    _sweep_three_kinds(stores, monkeypatch)
    bodies = [f.read_text(encoding="utf-8").lower()
              for f in config.CHAT_HISTORY_DIR.glob("chat_*.md")]
    assert any("create the snake game now" in b for b in bodies), \
        "codex assistant prose not recovered"


def test_sweep_recovers_opencode_assistant_prose(stores, monkeypatch):
    """The opencode fixture's two assistant replies (binary-search explanation) are
    recovered, and the chrome (`Build · MiniMax`, `minimax.io`, `▣`) does NOT leak."""
    from observatory import config
    _sweep_three_kinds(stores, monkeypatch)
    bodies = [f.read_text(encoding="utf-8")
              for f in config.CHAT_HISTORY_DIR.glob("chat_*.md")]
    opencode_body = next((b for b in bodies
                          if "binary search is an algorithm" in b), None)
    assert opencode_body is not None, "opencode assistant prose not recovered"
    # The 2nd opencode assistant turn
    assert "Binary search is not applicable" in opencode_body
    # Chrome must not leak
    assert "Build · MiniMax" not in opencode_body
    assert "minimax.io" not in opencode_body
    assert "▣" not in opencode_body
    assert "ctrl+p commands" not in opencode_body


def test_sweep_never_reads_durable_storage(stores, monkeypatch):
    """The migrated kinds NEVER touch ``~/.claude`` / ``~/.codex`` / opencode SQLite —
    if they do, the monkeypatched ``transcript_mod.resolve`` / ``read_tail`` RAISE."""
    _sweep_three_kinds(stores, monkeypatch)
    # No exception escaped = the durable branch was not entered for any of the 3 kinds.


def test_sweep_is_idempotent_across_runs(stores, monkeypatch):
    """A second identical sweep must not duplicate chat / tool / code rows."""
    from observatory import config
    _sweep_three_kinds(stores, monkeypatch)
    sizes = {
        "chat": sorted(p.stat().st_size for p in config.CHAT_HISTORY_DIR.glob("chat_*.md")),
        "tools": sorted(p.stat().st_size for p in config.TOOL_CALLS_DIR.glob("*.jsonl")),
        "code": sorted(p.stat().st_size for p in config.CODE_HISTORY_DIR.glob("*.md")),
    }
    import app as appmod
    appmod._archive_chat_history_once()   # 2nd sweep
    after = {
        "chat": sorted(p.stat().st_size for p in config.CHAT_HISTORY_DIR.glob("chat_*.md")),
        "tools": sorted(p.stat().st_size for p in config.TOOL_CALLS_DIR.glob("*.jsonl")),
        "code": sorted(p.stat().st_size for p in config.CODE_HISTORY_DIR.glob("*.md")),
    }
    assert sizes == after, f"sweep not idempotent:\n  before={sizes}\n  after={after}"


def test_phase_d_sync_code_and_tools_still_runs_for_each_kind(stores, monkeypatch):
    """Phase D's ``_sync_code_and_tools`` must still be called for claude/codex/opencode
    inside the screen branch — code/tool stores get populated for each pane."""
    from observatory import config
    import app as appmod

    _sweep_three_kinds(stores, monkeypatch)

    # At minimum, codex fixture contains Write + Edit on snake.py (2 code-change sections)
    # and claude fixture contains Write + Bash + Read + Edit on snake.py. opencode chat
    # fixture has no tools, so tool_calls/ for that pane will be empty (not asserted).
    md_files = list(config.CODE_HISTORY_DIR.glob("*.md"))
    jl_files = list(config.TOOL_CALLS_DIR.glob("*.jsonl"))
    assert md_files, "_sync_code_and_tools did not write any code_history files"
    # Codex + claude fixtures both touch snake.py; opencode fixture has no code.
    bodies = [f.read_text(encoding="utf-8") for f in md_files]
    assert any("snake.py" in b for b in bodies), \
        "_sync_code_and_tools did not run for the codex/claude fixtures"
    # Tools: codex + claude fixtures have Write/Bash/Read/Edit.
    assert jl_files, "_sync_code_and_tools did not write any tool_calls files"


def test_self_check_remains_green_after_app_edit():
    """The AST self-check (``app._self_check_sources``) must still pass after the
    Phase C app.py edit — opencode_screen is a pure parser (no I/O) and the sweep
    edit stays clean."""
    import app as appmod
    # If the self-check fails this raises RuntimeError on import; calling it again
    # here is belt-and-suspenders for the test harness.
    appmod._self_check_sources(appmod._PKG_ROOT)


def test_independence_grep_on_opencode_screen():
    """The independence grep from the briefing must return NOTHING when applied to
    the new parser module (no agent-folder I/O)."""
    import re
    import subprocess
    res = subprocess.run(
        ["grep", "-nE", r"\.codex|\.claude|sqlite|opencode.*\.db|json\.load|open\(",
         "observatory/opencode_screen.py"],
        capture_output=True, text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
     encoding="utf-8")
    assert res.stdout.strip() == "", (
        "independence grep matched in opencode_screen.py:\n" + res.stdout
    )


def test_sweep_handles_pane_without_kind(monkeypatch, stores):
    """Kinds not in CHAT_HISTORY_ARCHIVE_KINDS (e.g. shell / null) are silently skipped —
    the sweep never raises on an unknown pane."""
    from observatory import holo_terminal
    import app as appmod

    monkeypatch.setattr(holo_terminal, "list_panes_rich",
                        lambda: [_pane("P1", "shell", "bash")])
    monkeypatch.setattr(holo_terminal, "capture",
                        lambda *a, **k: "❯ hi\n● hello")
    _install_durable_guards(appmod, monkeypatch)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS",
                        ("claude", "codex", "opencode"))
    appmod._archive_chat_history_once()  # must not raise


def test_sweep_opencode_pane_does_not_call_opencode_db_reader(stores, monkeypatch):
    """Phase E: the opencode SQLite reader (``observatory/opencode_transcript``) was DELETED — it
    cannot be called if it does not exist. opencode panes are parsed from the screen
    (``opencode_screen``). Prove the SQLite reader module is gone, then run the sweep on an opencode
    pane and confirm it archives chat without raising."""
    import importlib
    from observatory import holo_terminal
    import app as appmod

    # Strongest possible "never reads opencode SQLite": the reader module no longer exists.
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("observatory.opencode_transcript")

    cap = Path(_OPENCODE_FIX).read_text(encoding="utf-8")
    monkeypatch.setattr(holo_terminal, "list_panes_rich",
                        lambda: [_pane("P_open", "opencode", "opencode")])
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: cap)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("opencode",))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("opencode",))
    _install_durable_guards(appmod, monkeypatch)

    appmod._archive_chat_history_once()   # screen-driven; must not raise
    # the opencode pane's chat was written from the screen (one file under the chat dir)
    assert list(Path(appmod.config.CHAT_HISTORY_DIR).glob("chat_*.md"))
