"""Phase 3 — the LIVE/terminal surface.

Covers the three new pieces of the terminal-centric Live page:
  * holo_terminal.list_panes_rich() parses the TAB-separated list-panes -F output (titles with
    spaces survive; the active flag is a bool; malformed rows are skipped);
  * actions.send_to_pane_by_id() gates on pane-id EXISTENCE (refused if the id is gone,
    sends input bytes when present) — the Live-page write path for arbitrary panes;
  * GET /api/terminals shape, and POST /api/pane/{pane_id}/send via the pane_id existence gate.

All read-only / monkeypatched: we never hit a real PTY here.
"""
from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

from observatory import actions, config, holo_terminal
# A4: the poller/archiver loops + their passes moved app.py -> runtime/loops.py. app.py
# re-exports them, so app-level patches still steer `_lifespan`; but a patch aimed at a
# global that a MOVED function reads (_pane_state, _board, _build_snapshot_safe,
# _history_pass) must land on runtime.loops or the function keeps using the real one and
# the test silently stops testing.
from runtime import loops as loopsmod


@pytest.fixture
def captured_sends(monkeypatch):
    """Capture every ptyd_client.input(sid, bytes) call instead of hitting ptyd.
    Returns a list of (sid, data_bytes) tuples — the ptyd write path."""
    sends = []
    def _fake_input(sid, data, source=None, atomic=False):
        # `source` declares human provenance and `atomic` says whether these bytes are one
        # composer message or keystrokes — both are ptyd input-ledger contract
        # (pty_terminal/ptyd/input_ledger.py). Accepted and ignored here: these tests are about
        # WHAT bytes reach the PTY, and the double must not drift from the real signature.
        sends.append((sid, data))
        return {"ok": True}
    monkeypatch.setattr(actions.ptyd_client, "input", _fake_input)
    # The send funnel's pop-up guard (2026-11-12) reads the screen before every AUTOMATED write and
    # refuses one it cannot read; these fake panes' screens are readable and show no pop-up.
    monkeypatch.setattr(actions.holo_terminal, "capture_checked", lambda target, lines=None: "")
    return sends


# ---- holo_terminal.list_panes_rich (now ptyd-backed) --------------------------------
# Phase D: list_panes_rich maps ptyd sessions -> the historical pane shape. These
# are REAL contract tests: they patch ptyd_client (the seam) and assert the mapping.

# ptyd session dicts (as GET /sessions returns them).
_PTYD_FIXTURE = [
    {"id": "a1b2c3", "label": "claude", "argv": ["claude"], "agent_kind": "claude",
     "alive": True, "cols": 99, "rows": 40, "pid": 111},
    {"id": "d4e5f6", "label": "shell-1", "argv": ["/bin/bash", "-i"], "agent_kind": "shell",
     "alive": False, "exit_code": 24, "cols": 200, "rows": 11, "pid": 222},
                                                                        # exited -> crash truth
    {"id": "", "label": "no-id", "argv": ["x"], "alive": True},      # missing id -> skipped
]


def test_list_panes_rich_maps_ptyd_sessions(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: list(_PTYD_FIXTURE))
    rows = holo_terminal.list_panes_rich()
    assert len(rows) == 2, "the id-less session is skipped"

    first = rows[0]
    assert first["pane_id"] == "a1b2c3"
    assert first["addr"] == "a1b2c3"              # stable id == addr
    assert first["command"] == "claude"           # basename(argv[0])
    assert first["window_name"] == "claude"       # label
    assert first["agent_kind"] == "claude"
    assert first["dead"] is False and first["alive"] is True
    assert first["pane_width"] == 99 and first["pane_height"] == 40

    # the exited bash session maps to a DEAD pane
    assert rows[1]["addr"] == "d4e5f6"
    assert rows[1]["command"] == "bash"           # basename("/bin/bash")
    assert rows[1]["dead"] is True
    assert rows[1]["lifecycle_state"] == "crashed" and rows[1]["exit_code"] == 24
    assert rows[1]["pane_width"] == 200


def test_list_panes_rich_reports_spawn_geometry_separately_from_live_size(monkeypatch):
    """pane_spawn_* is the SPAWN constant and must not track the live PTY size.

    A viewed tile shrinks the real PTY to its own box, so ``pane_width`` is the shrunk
    width for as long as someone is looking. A client that recorded THAT as "native"
    then sized its re-attach buffer to it while ptyd replayed bytes written at the spawn
    width — every line wrapped early and text painted over text (worst on inline
    renderers like claude, which never repaint their scrollback).
    """
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: list(_PTYD_FIXTURE))
    rows = holo_terminal.list_panes_rich()

    for row in rows:
        assert row["pane_spawn_width"] == config.PANE_SPAWN_COLS
        assert row["pane_spawn_height"] == config.PANE_SPAWN_ROWS

    # The two fixture panes report DIFFERENT live widths (99 and 200) — proof the spawn
    # fields above are a constant and not just the live value under another name.
    assert rows[0]["pane_width"] != rows[1]["pane_width"]
    assert rows[0]["pane_spawn_width"] == rows[1]["pane_spawn_width"]


def test_list_panes_rich_empty_when_ptyd_down(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    assert holo_terminal.list_panes_rich() == []


def test_list_panes_rich_reads_from_ptyd(monkeypatch):
    """It must source every session from ptyd_client.list_sessions (the real seam)."""
    called = {"n": 0}
    def _fake():
        called["n"] += 1
        return [{"id": "z9", "label": "x", "argv": ["bash"], "alive": True, "cols": 80, "rows": 24}]
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", _fake)
    rows = holo_terminal.list_panes_rich()
    assert called["n"] == 1, "list_panes_rich must call ptyd_client.list_sessions"
    assert rows[0]["pane_id"] == "z9"


# ---- actions.send_to_pane_by_id (existence gate) ----------------------------

def _present(*ids):
    """A fake holo_terminal.list_panes() returning the given pane ids."""
    return lambda: [{"pane_id": i, "addr": "x", "command": "claude"} for i in ids]


def test_send_by_id_refused_when_pane_absent(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%1", "%2"))
    r = actions.send_to_pane_by_id("%18", text="hello", enter=True)
    assert r["ok"] is False and r["sent"] is False
    assert "no longer exists" in r["error"]
    assert captured_sends == []           # CRUCIAL: nothing typed into a gone pane


def test_send_by_id_sends_when_present(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.send_to_pane_by_id("%18", text="echo hi", enter=True)
    assert r["ok"] is True and r["sent"] is True
    assert captured_sends == [("%18", b"echo hi"), ("%18", b"\r")]


def test_send_by_id_control_key(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.send_to_pane_by_id("%18", key="ctrl-c")
    assert r["ok"] is True
    assert captured_sends == [("%18", b"\x03")]


@pytest.mark.parametrize("key,expected", [
    ("left", b"\x1b[D"), ("right", b"\x1b[C"), ("up", b"\x1b[A"), ("down", b"\x1b[B"),
    ("tab", b"\t"), ("space", b" "),
])
def test_send_by_id_arrow_keys_allowed(monkeypatch, captured_sends, key, expected):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.send_to_pane_by_id("%18", key=key)
    assert r["ok"] is True
    assert captured_sends == [("%18", expected)]


def test_send_by_id_disallowed_key_refused(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.send_to_pane_by_id("%18", key="kill-server")
    assert r["ok"] is False and "not allowed" in r["error"]
    assert captured_sends == []


def test_send_by_id_nothing_to_send_refused(captured_sends):
    r = actions.send_to_pane_by_id("%18")
    assert r["ok"] is False and "nothing to send" in r["error"]
    assert captured_sends == []


# ---- answer-a-prompt: key SEQUENCE (menu navigation from the UI) ------------

def test_send_by_id_key_sequence_navigates_and_confirms(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.send_to_pane_by_id("%18", keys=["down", "down", "enter"])
    assert r["ok"] is True and r["sent"] is True
    assert captured_sends == [("%18", b"\x1b[B"), ("%18", b"\x1b[B"), ("%18", b"\r")]


def test_send_by_id_key_sequence_rejects_bad_key(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.send_to_pane_by_id("%18", keys=["down", "kill-server", "enter"])
    assert r["ok"] is False and "not allowed" in r["error"]
    assert captured_sends == []           # one bad key -> no partial send


# ---- holo_terminal.parse_prompt: extract a choice menu from a capture ----------------

_PROMPT_CAPTURE = "\n".join([
    "──────────────────────────────────────",
    "Should I commit the current batch now?",
    "",
    "❯ 1. Yes, commit now",
    "     Commit avatars, unified buttons, Gallery rename.",
    "  2. Keep tweaking first",
    "     Hold off; leave everything uncommitted.",
    "  3. Type something.",
    "  4. Chat about this",
    "──────────────────────────────────────",
])


def test_parse_prompt_extracts_options_and_current():
    p = holo_terminal.parse_prompt(_PROMPT_CAPTURE)
    assert p is not None
    assert [o["n"] for o in p["options"]] == [1, 2, 3, 4]
    assert p["options"][0]["label"].startswith("Yes, commit now")
    assert p["current"] == 0                 # ❯ sits on option 1
    assert p["options"][0]["selected"] is True
    assert p["question"] == "Should I commit the current batch now?"
    assert p["multi"] is False               # a plain numbered menu is single-select
    assert p["submit"] is False


# ---- multi-select (AskUserQuestion checkbox form) ---------------------------

_MULTI_CAPTURE = "\n".join([
    "Which features do you want to enable?",
    "",
    "❯ 1. [✔] Terminal font",
    "  2. [ ] Gallery bots",
    "  3. [✔] Chat panel",
    "  4. [ ] Voice",
    "Enter to select · Space to toggle · Tab/Arrow keys to navigate",
])


def test_parse_prompt_multi_select_checkboxes():
    p = holo_terminal.parse_prompt(_MULTI_CAPTURE)
    assert p is not None
    assert p["multi"] is True
    assert [o["n"] for o in p["options"]] == [1, 2, 3, 4]
    # the checkbox glyph is stripped from the visible label …
    assert p["options"][0]["label"] == "Terminal font"
    assert p["options"][1]["label"] == "Gallery bots"
    # … but its checked state is preserved
    assert [o["checked"] for o in p["options"]] == [True, False, True, False]
    assert p["current"] == 0                 # ❯ on option 1


def test_parse_prompt_multi_select_submit_row():
    """The ❯ can land on a non-numbered Next/Submit row; current points past the options."""
    cap = "\n".join([
        "Pick any that apply:",
        "1. [ ] Alpha",
        "2. [✔] Bravo",
        "❯    Submit",
    ])
    p = holo_terminal.parse_prompt(cap)
    assert p is not None
    assert p["multi"] is True
    assert p["submit"] is True
    assert p["current"] == 2                  # one past the last (0-based) option
    assert [o["checked"] for o in p["options"]] == [False, True]


def test_parse_prompt_question_skips_tab_and_separator_chrome():
    """The question is the prose above the options, NOT the tab/checkbox row."""
    cap = "\n".join([
        "☐ Claude art  ☐ Codex art  ✔ Submit  →",
        "",
        "What art for Codex / ChatGPT right now?",
        "",
        "❯ 1. Reuse current blue robots",
        "  2. Greyed placeholder",
        "Enter to select · Tab/Arrow keys to navigate · Esc to cancel",
    ])
    p = holo_terminal.parse_prompt(cap)
    assert p["question"] == "What art for Codex / ChatGPT right now?"
    assert [o["n"] for o in p["options"]] == [1, 2]


def test_parse_prompt_current_follows_selector():
    cap = "  1. Yes\n❯ 2. No, keep planning\n  3. Cancel"
    p = holo_terminal.parse_prompt(cap)
    assert p["current"] == 1 and p["options"][1]["selected"] is True


def test_parse_prompt_none_when_not_a_menu():
    assert holo_terminal.parse_prompt("just some text\nno options here") is None
    assert holo_terminal.parse_prompt("❯ 1. only one option") is None   # needs >= 2


def test_send_by_id_requires_pane_id(captured_sends):
    r = actions.send_to_pane_by_id("", text="x")
    assert r["ok"] is False and "pane_id required" in r["error"]
    assert captured_sends == []


def test_send_no_mode_injection_under_ptyd(monkeypatch, captured_sends):
    """A raw PTY has no copy-mode to swallow keys, so the send injects NO cancel
    keystroke — only the literal text + Enter reach the session, in order, even if some
    caller still reports a 'mode'. (pane_in_mode is a hardcoded no-op under ptyd.)"""
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%11"))
    monkeypatch.setattr(holo_terminal, "pane_in_mode", lambda target: True)   # must be ignored
    r = actions.send_to_pane_by_id("%11", text="say hi", enter=True)
    assert r["ok"] is True and r["sent"] is True
    assert captured_sends == [("%11", b"say hi"), ("%11", b"\r")]   # no cancel byte


# ---- actions.close_pane (ptyd kill, existence gate) -------------------------

@pytest.fixture
def captured_kills(monkeypatch):
    """Capture every ptyd_client.kill(sid, force) call instead of hitting ptyd."""
    kills = []
    def _fake_kill(sid, force=False):
        kills.append((sid, force))
        return {"ok": True}
    monkeypatch.setattr(actions.ptyd_client, "kill", _fake_kill)
    return kills


def test_close_refused_when_pane_absent(monkeypatch, captured_kills):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%1", "%2"))
    r = actions.close_pane("%18")
    assert r["ok"] is False and r["closed"] is False
    assert "no longer exists" in r["error"]
    assert captured_kills == []           # CRUCIAL: no kill issued for a gone session


def test_close_kills_session_when_present(monkeypatch, captured_kills):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = actions.close_pane("%18")
    assert r["ok"] is True and r["closed"] is True
    assert captured_kills == [("%18", True)]   # force=True (SIGKILL + drop)


def test_close_requires_pane_id(captured_kills):
    r = actions.close_pane("")
    assert r["ok"] is False and "pane_id required" in r["error"]
    assert captured_kills == []


def test_close_fails_closed_when_gate_raises(monkeypatch, captured_kills):
    """A destructive op must FAIL CLOSED (refuse), never raise, if the gate can't enumerate."""
    def _boom():
        raise RuntimeError("ptyd exploded")
    monkeypatch.setattr(holo_terminal, "list_panes", _boom)
    r = actions.close_pane("%18")          # must NOT raise
    assert r["ok"] is False and r["closed"] is False
    assert "could not enumerate" in r["error"]
    assert captured_kills == []             # never reached the kill


def test_send_by_id_fails_closed_when_gate_raises(monkeypatch, captured_sends):
    def _boom():
        raise RuntimeError("list_panes exploded")
    monkeypatch.setattr(holo_terminal, "list_panes", _boom)
    r = actions.send_to_pane_by_id("%18", text="x", enter=True)   # must NOT raise
    assert r["ok"] is False and r["sent"] is False
    assert "could not enumerate" in r["error"]
    assert captured_sends == []


# ---- endpoints --------------------------------------------------------------

def _get(path):
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path)

    return asyncio.run(_go())


def _post(path, body):
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, json=body)

    return asyncio.run(_go())


def test_api_terminals_shape():
    r = _get("/api/terminals")
    assert r.status_code == 200
    d = r.json()
    assert isinstance(d.get("terminals"), list)
    assert "generated_at" in d
    # each row must carry the documented keys
    for t in d["terminals"]:
        assert {"addr", "pane_id", "command", "title", "active", "state", "since_s"} <= set(t.keys())


def test_api_terminals_reports_unexpected_process_exit_as_crashed(monkeypatch):
    appmod = importlib.import_module("app")
    dead = {
        "addr": "dead-pane", "pane_id": "dead-pane", "command": "kimi", "title": "kimi",
        "active": False, "dead": True, "alive": False, "agent_kind": "kimi",
        "exit_code": 24, "pid": 222, "created_at": 1.0,
    }
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: [dict(dead)])
    monkeypatch.setattr(appmod.transcript_mod, "agent_process_for", lambda *_a, **_k: (None, None))

    r = _get("/api/terminals")
    assert r.status_code == 200
    row = r.json()["terminals"][0]
    assert row["dead"] is True and row["exit_code"] == 24
    assert row["lifecycle_state"] == "crashed"


def test_api_terminals_skips_crew_enrichment_with_zero_panes(monkeypatch):
    """Idle-CPU fast path: with no ptyd sessions, neither the crew registry's pane_crew_info()
    scan nor the ownership guard's owned_pane_ids() may run — nothing downstream would use their
    answer anyway (the per-pane loop never executes), so paying for either read is pure waste."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: [])

    calls = {"crew": 0, "ownership": 0}

    class _BoomRegistry:
        def pane_crew_info(self):
            calls["crew"] += 1
            raise AssertionError("pane_crew_info must not be called with zero panes")

    import crew
    monkeypatch.setattr(crew, "get_registry", lambda: _BoomRegistry())

    from loop_engine import ownership as _loop_ownership

    def _boom_owned(*a, **k):
        calls["ownership"] += 1
        raise AssertionError("owned_pane_ids must not be called with zero panes")

    monkeypatch.setattr(_loop_ownership, "owned_pane_ids", _boom_owned)

    r = _get("/api/terminals")
    assert r.status_code == 200
    assert r.json()["terminals"] == []
    assert calls == {"crew": 0, "ownership": 0}


def test_api_terminals_keeps_shared_media_target_states_independent(monkeypatch):
    appmod = importlib.import_module("app")
    # Two consumers, two modules since A4/A11: /api/terminals reads api.pane_live's binding, while the
    # _pane_state_pass driven below lives in runtime.loops and reads ITS binding. Patch both
    # with the SAME object or the route would report the unpatched real PaneState.
    fake_pane_state = holo_terminal.PaneState()
    monkeypatch.setattr(importlib.import_module("api.pane_live"), "_pane_state", fake_pane_state)
    monkeypatch.setattr(loopsmod, "_pane_state", fake_pane_state)
    panes = [
        {"addr": "ag-working", "pane_id": "ag-working", "command": "agy",
         "title": "antigravity", "active": False, "dead": False, "agent_kind": "antigravity"},
        {"addr": "ag-idle", "pane_id": "ag-idle", "command": "agy",
         "title": "antigravity", "active": False, "dead": False, "agent_kind": "antigravity"},
    ]
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: list(panes))
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "ag-working", "label": "antigravity", "argv": ["agy"]},
        {"id": "ag-idle", "label": "antigravity", "argv": ["agy"]},
    ])
    captures = {
        "ag-working": "1;1u1;1u\n⣾  Generating...\nGemini 3.5 Flash",
        "ag-idle": "ANTIGRAVITY_DONE\n? for shortcuts",
    }
    monkeypatch.setattr(appmod.holo_terminal, "capture",
                        lambda target, *a, **k: captures[str(target)])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda _pid: (None, None))

    from gallery_store import store as gstore
    from operator_settings import store as ops
    monkeypatch.setattr(ops, "effective_gallery_settings",
                        lambda: {"terminal_bindings": {}})
    monkeypatch.setattr(gstore, "target_for_terminal",
                        lambda *_a, **_k: ("neon-bot", "test"))
    monkeypatch.setattr(gstore, "resolved_media",
                        lambda _target, state: {"set_id": "robot", "photo_url": f"/{state}.png"})

    appmod._pane_state_pass()
    r = _get("/api/terminals")
    assert r.status_code == 200
    rows = {t["pane_id"]: t for t in r.json()["terminals"]}
    assert rows["ag-working"]["visual_state"] == "working"
    assert rows["ag-idle"]["visual_state"] == "idle"
    assert rows["ag-idle"]["visual_reason"] == "settled_idle"
    assert rows["ag-idle"]["media"]["photo_url"] == "/idle.png"
    assert "media_promoted_from" not in rows["ag-idle"]


def test_gather_panes_uses_per_pane_visual_state(monkeypatch):
    from loop_engine.models import PaneSnapshot

    appmod = importlib.import_module("app")
    panes = [
        {"addr": "fallback-ignored", "pane_id": "pane-1", "dead": False,
         "command": "codex", "agent_kind": "codex", "visual_state": "working"},
        {"addr": "pane-2", "dead": True, "command": "bash", "agent_kind": "shell",
         "visual_state": "working"},
        {"addr": "", "pane_id": "", "dead": False, "command": "skip", "agent_kind": "shell"},
    ]
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: list(panes))
    calls = []

    class FakePaneState:
        def visual_state(self, pane_id):
            calls.append(pane_id)
            return {"pane-1": "long_idle", "pane-2": None}[pane_id]

    monkeypatch.setattr(loopsmod, "_pane_state", FakePaneState())   # A4: gather_panes lives here

    assert appmod.gather_panes() == [
        PaneSnapshot(pane_id="pane-1", dead=False, visual_state="long_idle",
                     command="codex", agent_kind="codex"),
        PaneSnapshot(pane_id="pane-2", dead=True, visual_state="idle",
                     command="bash", agent_kind="shell"),
    ]
    assert calls == ["pane-1", "pane-2"]


def test_lifespan_registers_and_cancels_loop_engine_supervisor(monkeypatch):
    import sys
    import types
    from operator_settings import store as ops

    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod, "_tasks", [])
    monkeypatch.setattr(appmod, "_self_check_sources", lambda _root: None)
    monkeypatch.setattr(ops, "apply_to_config", lambda _config: 86400.0)

    class FakeRegistry:
        async def shutdown(self):
            return None

    monkeypatch.setitem(
        sys.modules,
        "crew",
        types.SimpleNamespace(get_registry=lambda: FakeRegistry()),
    )

    started = []
    cancelled = []

    async def _go():
        loop_engine_started = asyncio.Event()
        never_stop = asyncio.Event()

        async def _forever(name):
            started.append(name)
            if name == "loop_engine":
                loop_engine_started.set()
            try:
                await never_stop.wait()
            except asyncio.CancelledError:
                cancelled.append(name)
                raise

        async def fake_supervisor(gather):
            assert gather is appmod.gather_panes
            await _forever("loop_engine")

        monkeypatch.setattr(appmod, "_poller_loop", lambda: _forever("poller"))
        monkeypatch.setattr(appmod, "_chat_history_archiver_loop", lambda: _forever("archiver"))
        monkeypatch.setattr(appmod, "_crew_autoresume", lambda: _forever("autoresume"))
        monkeypatch.setattr(appmod.loop_engine_runner, "supervisor_loop", fake_supervisor)
        # T3: the conveyor's own autofeed supervisor loop, started beside loop_engine's —
        # stub it out the same way so this stays a pure task-bookkeeping check.
        from conveyor_engine import autofeed as train_autofeed
        monkeypatch.setattr(train_autofeed, "autofeed_loop", lambda **_kw: _forever("autofeed"))

        async with appmod._lifespan(appmod.app):
            await asyncio.wait_for(loop_engine_started.wait(), timeout=1.0)
            assert len(appmod._tasks) == 5
            assert "loop_engine" in started
            assert "autofeed" in started

    asyncio.run(_go())
    assert "loop_engine" in cancelled
    assert "autofeed" in cancelled
    assert appmod._tasks == []


def test_loop_engine_default_config_sends_nothing(monkeypatch, tmp_path):
    from loop_engine import runner
    from loop_engine.models import EngineConfig, PaneSnapshot, Rule, RuleSet, compile_match_patterns

    monkeypatch.setenv("OBSERVATORY_LOOP_ENGINE_DIR", str(tmp_path))
    gather_calls = []
    send_calls = []

    def gather():
        gather_calls.append(True)
        return [PaneSnapshot("pane-1", visual_state="idle")]

    def send(pane_id, word, allowed, dry_run):
        send_calls.append((pane_id, word, tuple(allowed), dry_run))
        return {"ok": True}

    deps = runner.Deps(
        gather_panes=gather,
        read_tail=lambda _sid: "rate limit",
        stat=lambda _sid: {"size": 10, "mtime": 1.0, "exists": True},
        load_config=lambda: EngineConfig(),
        send=send,
    )
    rule = Rule(name="rate_limit", category="x", action="continue", match=("rate limit",),
                _compiled=compile_match_patterns(("rate limit",), False))
    ram = {"stale": {}}

    assert runner.run_tick(deps, RuleSet(errors=(rule,)), {}, ram) == []
    assert gather_calls == []
    assert send_calls == []
    assert ram == {}


def test_poller_advances_pane_state_without_terminals_request(monkeypatch):
    appmod = importlib.import_module("app")
    pane_state = holo_terminal.PaneState()
    # A4: _poll_once + its passes read runtime.loops' globals, not app's.
    monkeypatch.setattr(loopsmod, "_pane_state", pane_state)
    monkeypatch.setattr(loopsmod, "_board", appmod.Board())
    monkeypatch.setattr(loopsmod, "_build_snapshot_safe", lambda: {})
    monkeypatch.setattr(loopsmod, "_history_pass", lambda: None)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: [
        {"addr": "pane-1", "pane_id": "pane-1", "dead": False, "agent_kind": "codex"},
    ])
    capture_calls = []

    def _capture(*args, **kwargs):
        capture_calls.append((args, kwargs))
        return "working\nesc to interrupt"

    monkeypatch.setattr(appmod.holo_terminal, "capture", _capture)

    asyncio.run(appmod._poll_once())
    current = pane_state.current_state("pane-1")
    assert current["state"] == "PROCESSING"
    assert current["visual_state"] == "working"
    before = len(capture_calls)
    assert pane_state.current_state("pane-1")["state"] == "PROCESSING"
    assert len(capture_calls) == before


# ---- PaneState: in-memory working-state duration tracking -------------------

def test_panestate_tracks_state_since_and_history(monkeypatch):
    ps = holo_terminal.PaneState()
    # t=100: an active turn ("esc to interrupt") -> PROCESSING, since stamped at 100
    # NB: patch `capture` on the IMPL module — PaneState.update reads its own module global,
    # not the `holo_terminal` re-export shim's rebound name.
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "running… esc to interrupt")
    assert ps.update("%1", 100.0) == "PROCESSING"
    assert ps.state_since("%1") == 100.0
    # t=103: still working, SAME text -> state held, since unchanged (duration grows)
    assert ps.update("%1", 103.0) == "PROCESSING"
    assert ps.state_since("%1") == 100.0
    # t=110: output changed, no interrupt affordance -> WAITING (a transition) -> since resets
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "a brand new output line")
    assert ps.update("%1", 110.0) == "WAITING"
    assert ps.state_since("%1") == 110.0
    # history records the transitions in order
    hist = ps.history("%1")
    assert [h["state"] for h in hist] == ["PROCESSING", "WAITING"]
    assert hist[0]["ts"] == 100.0 and hist[1]["ts"] == 110.0


def test_panestate_uses_qwen_busy_marker(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "qwen-1", "label": "qwen", "argv": ["qwen", "--yolo"]},
    ])
    ps = holo_terminal.PaneState()
    monkeypatch.setattr(
        holo_terminal, "capture",
        lambda *a, **k: "Thinking... (9s - esc to cancel)\nType your message",
    )
    assert ps.update("qwen-1", 100.0) == "PROCESSING"

    monkeypatch.setattr(
        holo_terminal, "capture",
        lambda *a, **k: "QWEN_BUSY_CAPTURE_DONE\nType your message",
    )
    assert ps.update("qwen-1", 101.0) == "WAITING"


def test_opencode_centered_busy_frame_uses_full_screen_then_settles(monkeypatch):
    """OpenCode's live status row is centered above a 300-row pane's last-30-row tail.

    Both inputs are complete 300x300 frames captured from the live OpenCode 1.18.18 pane: the
    second turn streaming with ``esc interrupt``, then the first turn settled and idle.
    """
    from observatory import config

    sessions = [
        {"id": "oc-1", "label": "opencode", "argv": ["opencode"]},
        {"id": "qwen-1", "label": "qwen", "argv": ["qwen", "--yolo"]},
    ]
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: sessions)
    monkeypatch.setattr(config, "IDLE_MS", 0)
    screens = Path(__file__).parent / "fixtures" / "screens"
    busy = (screens / "centered_opencode_reply.txt").read_text(encoding="utf-8")
    idle = (screens / "centered_opencode_hi_settled.txt").read_text(encoding="utf-8")
    assert len(busy.splitlines()) == len(idle.splitlines()) == 299
    assert "esc interrupt" in busy and "esc interrupt" not in idle
    screen = {"text": busy}
    budgets = []

    def _capture(_target, *, lines=None, **_kwargs):
        budgets.append(lines)
        rows = screen["text"].splitlines()
        return "\n".join(rows[-lines:]) if lines is not None else screen["text"]

    monkeypatch.setattr(holo_terminal, "capture", _capture)
    # This particular frame landed after the spinner row cleared but while OpenCode's busy-only
    # ``esc interrupt`` footer remained.  PaneState must still classify it as processing.
    assert holo_terminal.status_busy_token("oc-1") is None
    ps = holo_terminal.PaneState()
    assert ps.update("oc-1", 100.0, kind="opencode") == "PROCESSING"
    assert budgets == [None, None]

    screen["text"] = idle
    assert holo_terminal.status_busy_token("oc-1") is None
    assert ps.update("oc-1", 101.0, kind="opencode") == "IDLE"
    assert budgets[-2:] == [None, None]
    assert holo_terminal._state_capture_lines("qwen-1") == config.PANE_VIEW_LINES


def test_panestate_uses_antigravity_busy_marker(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "agy-1", "label": "antigravity",
         "argv": ["agy", "--dangerously-skip-permissions"]},
    ])
    ps = holo_terminal.PaneState()
    monkeypatch.setattr(
        holo_terminal, "capture",
        lambda *a, **k: "Generating...\nesc to cancel\nGemini 3.5 Flash",
    )
    assert ps.update("agy-1", 100.0) == "PROCESSING"

    monkeypatch.setattr(
        holo_terminal, "capture",
        lambda *a, **k: "ANTIGRAVITY_E2E_DONE\n? for shortcuts",
    )
    assert ps.update("agy-1", 101.0) == "WAITING"


def test_panestate_uses_antigravity_generating_line_when_footer_is_not_rendered(monkeypatch):
    """The live 1.1.14 screen renderer can retain the spinner-led status row while
    repaint/protocol residue displaces ``esc to cancel``.  Generating is itself a
    busy-only Antigravity status line and must animate the robot.
    """
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "agy-1", "label": "antigravity",
         "argv": ["agy", "--dangerously-skip-permissions"]},
    ])
    monkeypatch.setattr(config, "IDLE_MS", 0)
    screen = {"text": "1;1u1;1u\n⣾  Generating...\nGemini 3.5 Flash · low"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()

    assert ps.update("agy-1", 100.0, kind="antigravity") == "PROCESSING"
    assert ps.visual_state("agy-1") == "working"

    screen["text"] = "ANTIGRAVITY_DONE\n> " + "1;1u" * 4 + "\n? for shortcuts"
    assert ps.update("agy-1", 101.0, kind="antigravity") == "IDLE"
    screen["text"] = "ANTIGRAVITY_DONE\n> " + "1;1u" * 40 + "\n? for shortcuts"
    assert ps.update("agy-1", 122.0, kind="antigravity") == "IDLE"
    screen["text"] = "ANTIGRAVITY_DONE\n> " + "1;1u" * 80 + "\n? for shortcuts"
    assert ps.update("agy-1", 135.0, kind="antigravity") == "IDLE"
    assert ps.visual_state("agy-1") == "idle"


def test_panestate_catches_antigravity_busy_repaint_between_ten_second_polls(monkeypatch):
    """A short Antigravity turn can start and finish between state passes.

    Reproduce the live path through ptyd's real renderers: the raw ring contains a busy repaint
    followed by the settled repaint, so ``render=screen`` is already idle when PaneState samples
    it while ``render=strip`` still proves a NEW busy-only status frame crossed the PTY.
    """
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from ptyd import daemon as ptyd_daemon

    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "agy-1", "label": "antigravity",
         "argv": ["agy", "--dangerously-skip-permissions"]},
    ])
    monkeypatch.setattr(config, "IDLE_MS", 0)
    raw = {"bytes": (
        b"\x1b[2J\x1b[HAntigravity CLI 1.1.14\r\n"
        b"------------------------------------------------------------\r\n"
        b"> \r\n------------------------------------------------------------\r\n"
        b"? for shortcuts  Gemini 3.5 Flash - low"
    )}

    def _capture(_target, *, lines=None, scrollback=None):
        if scrollback is not None:
            return ptyd_daemon._strip_ansi(raw["bytes"])
        rendered = ptyd_daemon._render_screen(raw["bytes"], 120, 30)
        if lines is None:
            return rendered
        return "\n".join(rendered.splitlines()[-lines:])

    monkeypatch.setattr(holo_terminal, "capture", _capture)
    ps = holo_terminal.PaneState()
    assert ps.update("agy-1", 100.0, kind="antigravity") == "IDLE"
    assert ps.visual_state("agy-1") == "idle"

    raw["bytes"] += (
        b"\x1b[2J\x1b[H> tell me a long story about a lighthouse\r\n"
        b"\xe2\xa3\xbe  Generating...\r\n"
        b"------------------------------------------------------------\r\n"
        b"esc to cancel  Gemini 3.5 Flash - low"
        b"\x1b[=1;1u\x1b[=1;1u"
        b"\x1b[2J\x1b[H> tell me a long story about a lighthouse\r\n"
        b"The lighthouse story is complete.\r\n"
        b"------------------------------------------------------------\r\n"
        b"> \r\n------------------------------------------------------------\r\n"
        b"? for shortcuts  Gemini 3.5 Flash - low"
    )
    settled_screen = _capture("agy-1", lines=config.PANE_VIEW_LINES)
    assert "Generating" not in settled_screen and "esc to cancel" not in settled_screen
    assert "Generating" in _capture("agy-1", scrollback=True)
    assert holo_terminal._antigravity_busy_history_token(
        "The assistant is working on an ordinary sentence.") == (0, -1)

    # A service restart beside this already-settled pane seeds history; it must not replay the
    # old turn as current processing just because its ring still contains the busy repaint.
    restarted = holo_terminal.PaneState()
    assert restarted.update("agy-1", 109.0, kind="antigravity") == "IDLE"
    assert restarted.visual_state("agy-1") == "idle"

    # The current rendered screen is idle, but the new raw-history status frame must make this
    # sample PROCESSING so a 4-second /api/terminals observer sees a real robot busy state.
    assert ps.update("agy-1", 110.0, kind="antigravity") == "PROCESSING"
    assert ps.visual_state("agy-1") == "working"

    # With no later busy frame the historical signal is one-shot; normal settle timing resumes.
    assert ps.update("agy-1", 121.0, kind="antigravity") == "IDLE"
    assert ps.visual_state("agy-1") == "working"
    assert ps.update("agy-1", 131.0, kind="antigravity") == "IDLE"
    assert ps.visual_state("agy-1") == "finished"
    assert ps.update("agy-1", 144.0, kind="antigravity") == "IDLE"
    assert ps.visual_state("agy-1") == "idle"


def test_panestate_uses_kimi_busy_marker(monkeypatch):
    # Regression: kimi was missing from _PROCESSING_PATTERNS so a working pane fell back to claude's
    # "esc to interrupt" (never printed) and read as WAITING/IDLE. Its busy spinner is "Composing...".
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "kimi-1", "label": "kimi", "argv": ["kimi", "--auto"]},
    ])
    ps = holo_terminal.PaneState()
    monkeypatch.setattr(
        holo_terminal, "capture",
        lambda *a, **k: "⠇ Composing... 5s · 197 tokens\n── input ──",
    )
    assert ps.update("kimi-1", 100.0) == "PROCESSING"
    monkeypatch.setattr(   # idle: just the input box, no "Composing" -> not PROCESSING
        holo_terminal, "capture",
        lambda *a, **k: "Hello there!\n── input ──────────",
    )
    assert ps.update("kimi-1", 101.0) == "WAITING"


def test_panestate_uses_grok_busy_marker(monkeypatch):
    # Regression: grok was missing too. Its bottom bar GAINS "Ctrl+c:cancel │ Ctrl+Enter:interject"
    # only while a turn runs; idle shows only "Shift+Tab:mode │ Ctrl+.:shortcuts".
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "grok-1", "label": "grok", "argv": ["grok"]},
    ])
    ps = holo_terminal.PaneState()
    monkeypatch.setattr(
        holo_terminal, "capture",
        lambda *a, **k: "Shift+Tab:mode  │  Ctrl+c:cancel  │  Ctrl+Enter:interject  │  Ctrl+.:shortcuts",
    )
    assert ps.update("grok-1", 100.0) == "PROCESSING"
    monkeypatch.setattr(   # idle bar has only "Ctrl+.:shortcuts" -> not PROCESSING
        holo_terminal, "capture",
        lambda *a, **k: "Shift+Tab:mode  │  Ctrl+.:shortcuts",
    )
    assert ps.update("grok-1", 101.0) == "WAITING"


def test_panestate_codex_mcp_boot_banner_is_not_processing(monkeypatch):
    # Regression ("codex working out of the blue"): codex/claude reuse the SAME "esc to interrupt"
    # token in their MCP-server STARTUP banner, so a freshly-spawned pane that ran NO turn read
    # PROCESSING -> working -> finished purely from booting MCP. The boot line must NOT match; a real
    # turn footer (own line, no "Starting MCP servers") still must.
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "codex-1", "label": "codex", "argv": ["codex"]},
    ])
    ps = holo_terminal.PaneState()
    monkeypatch.setattr(   # the exact boot banner from the bug report
        holo_terminal, "capture",
        lambda *a, **k: "Codex\nStarting MCP servers (0/2): codex_apps, example-mcp-vault (0s • esc to interrupt)\n›",
    )
    assert ps.update("codex-1", 100.0) == "WAITING"     # booting, not a turn -> NOT PROCESSING
    monkeypatch.setattr(   # a real turn: affordance on its own footer line
        holo_terminal, "capture",
        lambda *a, **k: "● Working…\n  Reading 2 files\n\nCtrl+T transcript · esc to interrupt",
    )
    assert ps.update("codex-1", 101.0) == "PROCESSING"


def test_panestate_prune_drops_stale_panes(monkeypatch):
    """prune() keeps only currently-live panes so _panes can't accumulate dead ones."""
    ps = holo_terminal.PaneState()
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "x")
    ps.update("%1", 1.0); ps.update("%2", 1.0); ps.update("%3", 1.0)
    assert len(ps._panes) == 3
    removed = ps.prune(["%1", "%3"])          # %2 no longer exists
    assert removed == 1
    assert set(ps._panes.keys()) == {"%1", "%3"}


def test_panestate_evicts_over_max_panes(monkeypatch):
    """Backstop: even without prune(), distinct panes are capped at STATE_MAX_PANES."""
    from observatory import config
    monkeypatch.setattr(config, "STATE_MAX_PANES", 5)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "x")
    ps = holo_terminal.PaneState()
    for i in range(20):
        ps.update("%%%d" % i, float(i))       # 20 distinct keys, increasing last_change_ts
    assert len(ps._panes) <= 5
    assert "%19" in ps._panes                  # newest survives; oldest evicted


def test_panestate_history_is_capped(monkeypatch):
    from observatory import config
    ps = holo_terminal.PaneState()
    cap = config.STATE_HISTORY_CAP
    # alternate PROCESSING <-> WAITING every step so EACH update is a real transition
    for i in range(cap + 10):
        txt = "esc to interrupt" if i % 2 == 0 else f"new line {i}"
        monkeypatch.setattr(holo_terminal, "capture", lambda *a, _t=txt, **k: _t)
        ps.update("%1", float(i))
    assert len(ps.history("%1")) <= cap


def test_visual_state_full_prompt_lifecycle(monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "FINISHED_DISPLAY_S", 12.0)
    monkeypatch.setattr(config, "LONG_IDLE_S", 180.0)
    monkeypatch.setattr(config, "THINKING_TIMEOUT_S", 45.0)
    monkeypatch.setattr(config, "WORK_SETTLE_S", 5.0)  # short settle for test speed
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("%1", 100.0, "baseline")
    assert ps.visual_state("%1") == "thinking"
    assert ps.update("%1", 101.0) == "WAITING"
    assert ps.visual_state("%1") == "thinking"
    screen["text"] = "baseline\nuser prompt"
    ps.update("%1", 102.0)
    assert ps.visual_state("%1") == "thinking"  # echoed prompt is not work evidence
    screen["text"] = "baseline\nuser prompt\nassistant output"
    ps.update("%1", 103.0)
    assert ps.visual_state("%1") == "thinking"
    assert ps.visual_reason("%1") == "awaiting_tool_or_settle"
    # Output stops — stays thinking during WORK_SETTLE_S grace window (103→108)
    ps.update("%1", 104.0)
    assert ps.visual_state("%1") == "thinking"
    assert ps.visual_reason("%1") == "awaiting_work_evidence"
    # After WORK_SETTLE_S (5 s) of silence with no tool calls → idle
    ps.update("%1", 109.0)
    assert ps.visual_state("%1") == "idle"
    assert ps.visual_reason("%1") == "thinking_settled_without_tools"
    ps.update("%1", 122.0)
    assert ps.visual_state("%1") == "idle"
    ps.update("%1", 289.0)
    assert ps.visual_state("%1") == "long_idle"


def test_provider_recorded_current_prompt_settles_on_next_tick(monkeypatch):
    """The provider fact is positive completion; the 20-second screen guess is not consulted."""
    monkeypatch.setattr(config, "WORK_SETTLE_S", 20.0)
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 7, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-1", 100.0, "baseline", input_seq=7, source="observatory_sendbox")

    screen["text"] = "baseline\nhi\nhello"
    ps.update("provider-1", 101.0, kind="claude")
    assert ps.visual_state("provider-1") == "thinking"
    observation["recorded_turn"] = {
        "input_seq": 7, "input_source": "observatory_sendbox",
        "provider": "provider_claude", "turn_seq": 0,
        "record_uuids": ["reply-7"],
        "provider_recorded_at": "2026-08-19T09:15:15+03:00",
        "published_at": "2026-08-19T09:15:16+03:00",
    }
    ps.update("provider-1", 102.0, kind="claude")

    assert ps.visual_state("provider-1") == "idle"
    assert ps.visual_reason("provider-1") == "provider_turn_recorded"
    assert ps.visual_history("provider-1")[-1] == {
        "state": "idle", "ts": 102.0, "reason": "provider_turn_recorded"}


def test_provider_pane_without_recorded_turn_keeps_screen_settle_fallback(monkeypatch):
    monkeypatch.setattr(config, "WORK_SETTLE_S", 5.0)
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: {
        "recorded_turn": None,
        "latest_input": {"input_seq": 4, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    })
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-2", 100.0, "baseline", input_seq=4, source="observatory_sendbox")
    screen["text"] = "baseline\nhi\nreply"
    ps.update("provider-2", 101.0, kind="claude")
    ps.update("provider-2", 107.0, kind="claude")

    assert ps.visual_state("provider-2") == "idle"
    assert ps.visual_reason("provider-2") == "thinking_settled_without_tools"


def test_direct_terminal_provider_turn_animates_then_settles(monkeypatch):
    screen = {"text": "baseline\ndirect prompt"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 9, "input_source": "direct_terminal", "at": 100.0},
        "latest_direct_terminal": {
            "input_seq": 9, "input_source": "direct_terminal", "at": 100.0},
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()

    ps.update("provider-direct", 101.0, kind="codex")
    assert ps.visual_state("provider-direct") == "thinking"
    observation["recorded_turn"] = {
        "input_seq": 9, "input_source": "direct_terminal",
        "provider": "provider_codex", "turn_seq": 3,
        "record_uuids": ["reply-9"],
        "provider_recorded_at": "2026-08-19T09:16:01+03:00",
        "published_at": "2026-08-19T09:16:02+03:00",
    }
    screen["text"] += "\nprovider reply"
    ps.update("provider-direct", 102.0, kind="codex")

    assert ps.visual_state("provider-direct") == "idle"
    assert ps.visual_reason("provider-direct") == "provider_turn_recorded"


@pytest.mark.parametrize(
    "kind",
    ("claude", "codex", "kimi", "qwen", "grok", "opencode", "hermes", "antigravity"),
)
def test_committed_direct_terminal_enters_thinking_without_provider_binding(
        monkeypatch, kind):
    """Door 2 entry is a ptyd fact, not a provider-binding side effect, on every robot lane."""
    ledger = {"events": []}
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    monkeypatch.setattr(holo_terminal.ptyd_client, "input_log", lambda *_a, **_k: ledger)
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: None)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "stable idle composer")
    ps = holo_terminal.PaneState()
    ps.update(f"direct-{kind}", 99.0, kind=kind)

    ledger["events"] = [{
        "seq": 1, "source": "direct_terminal", "at": 100.0, "text": "hi",
        "sources": ["direct_terminal"],
    }]
    assert ps.refresh_provider_signal(f"direct-{kind}", 101.0, kind=kind) is True
    assert ps.visual_state(f"direct-{kind}") == "thinking"
    assert ps.visual_reason(f"direct-{kind}") == "direct_terminal_prompt"
    assert ps._panes[f"direct-{kind}"]["prompt_submitted_at"] == 100.0


@pytest.mark.parametrize("kind,stable_screen", [
    ("qwen", "qwen-code\n> "),
    ("opencode", "OpenCode\nAsk anything..."),
    ("antigravity", "Antigravity\nType your message"),
    ("grok", "Shift+Tab:mode │ Ctrl+.:shortcuts"),
])
def test_measured_marker_blind_lanes_animate_from_direct_ledger_on_first_tick(
        monkeypatch, kind, stable_screen):
    """The four measured idle-screen shapes cannot postpone Door 2 status until a marker."""
    ledger = {"events": []}
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    monkeypatch.setattr(holo_terminal.ptyd_client, "input_log", lambda *_a, **_k: ledger)
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: None)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: stable_screen)
    ps = holo_terminal.PaneState()
    ps.update(f"measured-{kind}", 94.0, kind=kind)
    ledger["events"] = [{
        "seq": 4, "source": "direct_terminal", "at": 100.0,
        "text": "tell me a long story about a lighthouse",
        "sources": ["direct_terminal"],
    }]

    assert ps.update(f"measured-{kind}", 100.3, kind=kind) == "IDLE"
    assert ps.visual_state(f"measured-{kind}") == "thinking"
    assert ps.visual_reason(f"measured-{kind}") == "direct_terminal_prompt"


def test_sendbox_ledger_identity_is_stamped_once_without_restarting_settle(monkeypatch):
    """The send hook and ledger row share one seq; replay cannot extend the shipped timing."""
    monkeypatch.setattr(config, "WORK_SETTLE_S", 20.0)
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    monkeypatch.setattr(holo_terminal.ptyd_client, "input_log", lambda *_a, **_k: {
        "events": [{"seq": 7, "source": "observatory_sendbox", "at": 100.0,
                    "text": "hi", "sources": ["observatory_sendbox"]}],
    })
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: None)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "stable baseline")
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "sendbox-once", 100.0, "stable baseline", input_seq=7,
        source="observatory_sendbox")

    assert ps.refresh_provider_signal("sendbox-once", 105.0, kind="claude") is False
    ps.mark_prompt_submitted(
        "sendbox-once", 105.0, "stable baseline", input_seq=7,
        source="observatory_sendbox")
    rec = ps._panes["sendbox-once"]
    assert rec["prompt_submitted_at"] == 100.0
    assert [row["state"] for row in ps.visual_history("sendbox-once")] == ["thinking"]

    ps.update("sendbox-once", 121.0, kind="claude")
    assert ps.visual_state("sendbox-once") == "idle"
    assert ps.visual_reason("sendbox-once") == "thinking_settled_without_tools"


@pytest.mark.parametrize("events", [
    [],                                                        # draft / enter=False / control key
    [{"seq": 1, "source": "", "at": 100.0, "text": "machine briefing"}],
    [{"seq": 1, "source": "direct_terminal", "at": 100.0, "text": "   "}],
    [{"seq": 1, "source": "direct_terminal", "at": 100.0, "text": "1",
      "mixed": True}],                                       # mixed/menu writer
])
def test_non_submitting_or_non_human_ledger_shapes_do_not_enter_thinking(
        monkeypatch, events):
    ledger = {"events": []}
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    monkeypatch.setattr(holo_terminal.ptyd_client, "input_log", lambda *_a, **_k: ledger)
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: None)
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "stable idle composer")
    ps = holo_terminal.PaneState()
    ps.update("not-a-message", 99.0, kind="qwen")
    ledger["events"] = events

    assert ps.refresh_provider_signal("not-a-message", 101.0, kind="qwen") is False
    assert ps.visual_state("not-a-message") == "idle"
    assert ps._panes["not-a-message"]["prompt_submitted_at"] is None


def test_completed_direct_turn_between_sweeps_gets_one_busy_poll(monkeypatch):
    screen = {"text": "baseline\nhi\nhello"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": {
            "input_seq": 11, "input_source": "direct_terminal",
            "provider": "provider_codex", "turn_seq": 4,
        },
        "latest_input": {"input_seq": 11, "input_source": "direct_terminal", "at": 100.0},
        "latest_direct_terminal": {
            "input_seq": 11, "input_source": "direct_terminal", "at": 100.0},
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    # Seed the pane before the direct event appears, like the process-lifetime poller does.
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: None)
    ps.update("fast-direct", 99.0, kind="codex")
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)

    assert ps.refresh_provider_signal("fast-direct", 101.0, kind="codex") is True
    assert ps.visual_state("fast-direct") == "thinking"
    assert ps.visual_reason("fast-direct") == "direct_terminal_prompt"
    assert ps.refresh_provider_signal("fast-direct", 102.0, kind="codex") is True
    assert ps.visual_state("fast-direct") == "idle"
    assert ps.visual_reason("fast-direct") == "provider_turn_recorded"


def test_provider_completion_after_tool_work_finishes_on_next_tick(monkeypatch):
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 2, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-tool", 100.0, "baseline", input_seq=2, source="observatory_sendbox")
    screen["text"] = "baseline\n  Bash(pytest -q)"
    ps.update("provider-tool", 101.0, kind="codex")

    assert ps.visual_state("provider-tool") == "working"
    assert ps.visual_reason("provider-tool") == "tool_call_observed"
    observation["recorded_turn"] = {
        "input_seq": 2, "input_source": "observatory_sendbox",
        "provider": "provider_codex", "turn_seq": 1,
        "record_uuids": ["reply-2"],
    }
    ps.update("provider-tool", 102.0, kind="codex")

    assert ps.visual_state("provider-tool") == "finished"
    assert ps.visual_reason("provider-tool") == "provider_turn_recorded"
    assert ps.visual_history("provider-tool")[-1] == {
        "state": "finished", "ts": 102.0, "reason": "provider_turn_recorded"}


def test_provider_fact_settles_after_marker_only_processing_promotion(monkeypatch):
    """A transient busy footer must not discard the exact identity before publication."""
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "provider-qwen", "label": "qwen", "argv": ["qwen", "--yolo"]},
    ])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 8, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-qwen", 100.0, "baseline", input_seq=8, source="observatory_sendbox")

    screen["text"] = "baseline\nThinking... (9s - esc to cancel)\nhi"
    assert ps.update("provider-qwen", 101.0, kind="qwen") == "PROCESSING"
    assert ps.visual_state("provider-qwen") == "working"
    assert ps.visual_reason("provider-qwen") == "processing_marker"

    observation["recorded_turn"] = {
        "input_seq": 8, "input_source": "observatory_sendbox",
        "provider": "provider_qwen", "turn_seq": 1,
        "record_uuids": ["reply-8"],
    }
    screen["text"] = "hi\nHello! How can I help?"
    ps.update("provider-qwen", 102.0, kind="qwen")

    assert ps.visual_state("provider-qwen") == "finished"
    assert ps.visual_reason("provider-qwen") == "provider_turn_recorded"


def test_provider_fact_finishes_marker_promoted_work_even_if_old_tool_row_remains(monkeypatch):
    """A complete current-turn record outranks stale screen evidence from that same turn."""
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 9, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-codex-tool", 100.0, "baseline", input_seq=9,
        source="observatory_sendbox")

    screen["text"] = "baseline\nesc to interrupt"
    assert ps.update("provider-codex-tool", 120.0, kind="codex") == "PROCESSING"
    assert ps.visual_state("provider-codex-tool") == "working"
    assert ps.visual_reason("provider-codex-tool") == "processing_marker"

    observation["recorded_turn"] = {
        "input_seq": 9, "input_source": "observatory_sendbox",
        "provider": "provider_codex", "turn_seq": 2,
        "record_uuids": ["reply-9"],
    }
    screen["text"] = "baseline\n  Bash(pytest -q)"
    ps.update("provider-codex-tool", 121.0, kind="codex")

    assert ps.visual_state("provider-codex-tool") == "finished"
    assert ps.visual_reason("provider-codex-tool") == "provider_turn_recorded"


def test_provider_working_survives_multi_tool_quiet_gaps_without_record(monkeypatch):
    """Two-to-ten-second inter-tool pauses remain working until positive completion exists."""
    monkeypatch.setattr(config, "WORK_SETTLE_S", 20.0)
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 21, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-multi-tool", 100.0, "baseline", input_seq=21,
        source="observatory_sendbox")

    screen["text"] = "baseline\n  Bash(first-tool)"
    ps.update("provider-multi-tool", 101.0, kind="codex")
    assert ps.visual_state("provider-multi-tool") == "working"

    screen["text"] = "first tool output"
    ps.update("provider-multi-tool", 102.0, kind="codex")
    ps.update("provider-multi-tool", 110.0, kind="codex")  # 8-second quiet gap
    assert ps.visual_state("provider-multi-tool") == "working"
    assert ps.visual_reason("provider-multi-tool") == "settling"

    screen["text"] = "baseline\n  Bash(second-tool)"
    ps.update("provider-multi-tool", 111.0, kind="codex")
    screen["text"] = "second tool output"
    ps.update("provider-multi-tool", 112.0, kind="codex")
    ps.update("provider-multi-tool", 122.0, kind="codex")  # 10-second quiet gap
    assert ps.visual_state("provider-multi-tool") == "working"
    assert ps.visual_reason("provider-multi-tool") == "settling"

    # If publication is unavailable, a stale settled tool row must not disable the timer safety
    # net: an unchanged screen still finishes only after the full historical window.
    screen["text"] = "baseline\n  Bash(second-tool)"
    ps.update("provider-multi-tool", 123.0, kind="codex")
    ps.update("provider-multi-tool", 142.0, kind="codex")
    assert ps.visual_state("provider-multi-tool") == "working"
    ps.update("provider-multi-tool", 143.0, kind="codex")
    assert ps.visual_state("provider-multi-tool") == "finished"
    assert ps.visual_reason("provider-multi-tool") == "work_settled"


def test_previous_provider_fact_cannot_finish_work_with_newer_open_input(monkeypatch):
    """A newer committed prompt makes the previous turn's record ineligible for fast settle."""
    monkeypatch.setattr(config, "WORK_SETTLE_S", 20.0)
    screen = {"text": "baseline\nesc to interrupt"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    observation = {
        "recorded_turn": None,
        "latest_input": {"input_seq": 31, "input_source": "observatory_sendbox", "at": 100.0},
        "latest_direct_terminal": None,
    }
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: observation)
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted(
        "provider-pending", 100.0, "baseline", input_seq=31,
        source="observatory_sendbox")
    ps.update("provider-pending", 120.0, kind="codex")
    assert ps.visual_state("provider-pending") == "working"

    observation["recorded_turn"] = {
        "input_seq": 31, "input_source": "observatory_sendbox",
        "provider": "provider_codex", "turn_seq": 4, "record_uuids": ["reply-31"],
    }
    observation["latest_input"] = {
        "input_seq": 32, "input_source": "observatory_sendbox", "at": 121.0}
    screen["text"] = "first reply complete"
    ps.update("provider-pending", 121.0, kind="codex")

    assert ps.visual_state("provider-pending") == "working"
    assert ps.visual_reason("provider-pending") == "settling"

    ps.mark_prompt_submitted(
        "provider-pending", 122.0, screen["text"], input_seq=32,
        source="observatory_sendbox")
    screen["text"] += "\nesc to interrupt"
    ps.update("provider-pending", 123.0, kind="codex")
    assert ps.visual_state("provider-pending") == "thinking"
    assert ps.visual_reason("provider-pending") != "provider_turn_recorded"


def test_screen_working_keeps_stability_and_finished_display_timers(monkeypatch):
    """No provider binding means the historical working and finished timers are unchanged."""
    monkeypatch.setattr(config, "WORK_SETTLE_S", 20.0)
    monkeypatch.setattr(config, "FINISHED_DISPLAY_S", 12.0)
    monkeypatch.setattr(holo_terminal, "_provider_turn_observation", lambda _target: None)
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("screen-work", 100.0, "baseline")

    screen["text"] = "baseline\n  Bash(pytest -q)"
    ps.update("screen-work", 101.0, kind="codex")
    screen["text"] = "command output complete"
    ps.update("screen-work", 102.0, kind="codex")
    ps.update("screen-work", 121.0, kind="codex")
    assert ps.visual_state("screen-work") == "working"
    assert ps.visual_reason("screen-work") == "settling"

    ps.update("screen-work", 122.0, kind="codex")
    assert ps.visual_state("screen-work") == "finished"
    assert ps.visual_reason("screen-work") == "work_settled"
    ps.update("screen-work", 133.0, kind="codex")
    assert ps.visual_state("screen-work") == "finished"
    assert ps.visual_reason("screen-work") == "finished_display_window"
    ps.update("screen-work", 135.0, kind="codex")
    assert ps.visual_state("screen-work") == "idle"


def test_screen_source_never_reads_provider_input_ledger(monkeypatch):
    from chat_history import provider_binding_clock, provider_session_registry

    monkeypatch.setattr(provider_session_registry, "lookup", lambda _target: {
        "effective_source": "screen", "last_provider_turn_recorded": {"input_seq": 99}})
    monkeypatch.setattr(
        provider_binding_clock, "input_log",
        lambda _target: (_ for _ in ()).throw(AssertionError("screen pane read provider ledger")))

    assert holo_terminal._provider_turn_observation("screen-only") is None


def test_visual_state_processing_without_tools_stays_thinking(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "kimi-1", "label": "kimi", "argv": ["kimi", "--auto"]},
    ])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("kimi-1", 100.0, "baseline")

    screen["text"] = "Composing... 5s\nhello"
    assert ps.update("kimi-1", 101.0, kind="kimi") == "PROCESSING"
    assert ps.visual_state("kimi-1") == "thinking"
    assert ps.visual_reason("kimi-1") == "processing_without_tools"


def test_visual_state_processing_without_extractor_promotes_to_working(monkeypatch):
    # Issue #2 complement: grok/qwen are in config.SCREEN_TOOL_BLIND_KINDS — they now HAVE extractors
    # but their tools aren't on the live screen (qwen repaints off-screen, grok reports writes only in
    # late flickery prose), so the tool-driven gate can never observe one THERE. For them the
    # PROCESSING footer ALONE must promote thinking->working, otherwise they sit on "thinking" the
    # whole turn. (kimi above has SCREEN tool evidence, so it correctly stays thinking.)
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "grok-1", "label": "grok", "argv": ["grok"]},
    ])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("grok-1", 100.0, "baseline")

    # grok's busy footer (Ctrl+c:cancel) -> PROCESSING; no extractor -> promote to working
    screen["text"] = "Shift+Tab:mode  │  Ctrl+c:cancel  │  Ctrl+Enter:interject\nthinking out loud"
    assert ps.update("grok-1", 101.0, kind="grok") == "PROCESSING"
    assert ps.visual_state("grok-1") == "working"
    assert ps.visual_reason("grok-1") == "processing_marker"


def test_visual_state_processing_promotes_to_working_after_grace(monkeypatch):
    # Regression: claude renders tools as a COLLAPSED summary its extractor misses (and scrolls the
    # individual lines off the tail), so a BUSY (PROCESSING) pane must not sit on "thinking" forever.
    # Inside the grace window it stays thinking; once busy past the grace the footer alone = working.
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "claude-1", "label": "claude", "argv": ["claude"]},
    ])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("claude-1", 100.0, "baseline")
    # busy footer (esc to interrupt) but PURE reasoning — the thinking spinner, no tool/work-activity
    # progress and nothing the extractor reads -> the grace cap is the only thing that can promote it.
    screen["text"] = "✢ Determining… (45s · ↓ 2.7k tokens)\nesc to interrupt"
    ps.update("claude-1", 105.0, kind="claude")            # +5s, within the 10s grace
    assert ps.visual_state("claude-1") == "thinking"
    assert ps.visual_reason("claude-1") == "processing_without_tools"
    ps.update("claude-1", 120.0, kind="claude")            # +20s, past grace -> working via footer
    assert ps.visual_state("claude-1") == "working"
    assert ps.visual_reason("claude-1") == "processing_marker"


def test_visual_state_claude_collapsed_progress_promotes_instantly(monkeypatch):
    # claude's real tool render is a collapsed PRESENT-tense progress line, captured live:
    # "● Reading 1 file, running 4 shell commands…". _has_work_activity matches it so the pane flips
    # to working INSTANTLY (here at +2s, well within the 10s grace) instead of waiting for the cap.
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "claude-2", "label": "claude", "argv": ["claude"]},
    ])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("claude-2", 100.0, "baseline")
    screen["text"] = "● Reading 1 file, running 4 shell commands…\nesc to interrupt"
    ps.update("claude-2", 102.0, kind="claude")
    assert ps.visual_state("claude-2") == "working"
    assert ps.visual_reason("claude-2") == "tool_call_observed"


def test_work_activity_pattern_matches_present_not_past_or_prose():
    # STRUCTURE not token: present-continuous progress = working; the PAST-tense completed line and an
    # ordinary prose mention of a file count must NOT match (else a reply would flip to "working").
    has = holo_terminal.PaneState._has_work_activity
    assert has("claude", "● Reading 1 file, running 4 shell commands…")
    assert has("claude", "Running 3 shell commands…")
    assert not has("claude", "Read 1 file, ran 4 shell commands")          # completed (past tense)
    assert not has("claude", "I'm reading 3 files to understand the bug.")  # prose, not line-anchored
    assert not has("kimi", "● Reading 1 file, running 4 shell commands…")   # claude-only pattern


def test_visual_state_tool_call_starts_working_from_prompt_baseline(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("%1", 100.0, "baseline")

    screen["text"] = "baseline\n  Bash(pytest -q)"
    assert ps.update("%1", 101.0, kind="codex") == "WAITING"
    assert ps.visual_state("%1") == "working"
    assert ps.visual_reason("%1") == "tool_call_observed"


def test_visual_state_wavefront_buffered_holds_thinking_until_done(monkeypatch):
    # wavefront output is fully buffered (a blocking complete() printed all at once) and its TUI has no
    # interrupt footer, so mid-turn the screen is byte-identical to idle. A prompted wavefront must NOT
    # settle to idle on screen-stability (issue #1) — only on a turn-DONE marker or THINKING_TIMEOUT.
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "wf-1", "label": "wavefront", "argv": ["wavefront", "--model", "gemma"]},
    ])
    # baseline = the submitted goal echoed after the branded prompt (NOT a bare trailing prompt).
    screen = {"text": "◆ gemma › build a lighthouse module"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("wf-1", 100.0, screen["text"])

    # 25 s in, still buffering (unchanged screen, no output, no done marker): stable_for >= WORK_SETTLE_S
    # (20 s) yet it must STAY thinking — a non-buffered runtime would have settled to idle here.
    ps.update("wf-1", 125.0, kind="wavefront")
    assert ps.visual_state("wf-1") == "thinking"
    assert ps.visual_reason("wf-1") != "thinking_settled_without_tools"

    # the buffered reply finally dumps with a turn-DONE marker; once it settles -> idle.
    screen["text"] = "Built the lighthouse module.\n✓ done\n◆ gemma ›"
    ps.update("wf-1", 130.0, kind="wavefront")   # done appears (hash change) — not settled yet
    ps.update("wf-1", 155.0, kind="wavefront")   # stable 25 s WITH a done marker -> idle
    assert ps.visual_state("wf-1") == "idle"


def test_visual_state_wavefront_buffered_idles_at_thinking_timeout(monkeypatch):
    # Even with no DONE marker ever shown, a buffered pane must still idle at THINKING_TIMEOUT_S so a
    # genuinely-finished/hung turn can't hold "thinking" forever.
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [
        {"id": "wf-2", "label": "wavefront", "argv": ["wavefront"]},
    ])
    screen = {"text": "◆ gemma › summarize the readme"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("wf-2", 100.0, screen["text"])
    ps.update("wf-2", 130.0, kind="wavefront")
    assert ps.visual_state("wf-2") == "thinking"          # 30 s: still held
    ps.update("wf-2", 150.0, kind="wavefront")            # 50 s >= THINKING_TIMEOUT_S
    assert ps.visual_state("wf-2") == "idle"
    assert ps.visual_reason("wf-2") == "thinking_timeout"


def test_visual_state_ignores_old_visible_tool_calls(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    baseline = "previous turn\n  Read(old.py)"
    screen = {"text": baseline}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("%1", 100.0, baseline)

    screen["text"] = baseline + "\nechoed prompt"
    ps.update("%1", 101.0, kind="codex")
    assert ps.visual_state("%1") == "thinking"
    assert ps.visual_reason("%1") == "prompt_echo_observed"

    screen["text"] = baseline + "\nechoed prompt\n  Bash(pytest -q)"
    ps.update("%1", 102.0, kind="codex")
    assert ps.visual_state("%1") == "working"
    assert ps.visual_reason("%1") == "tool_call_observed"


def test_visual_state_tool_detection_falls_back_on_redraw(monkeypatch):
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    baseline = "previous turn\n  Read(old.py)"
    screen = {"text": baseline}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("%1", 100.0, baseline)

    screen["text"] = "fresh repaint\n  Read(old.py)\n  Bash(pytest -q)"
    ps.update("%1", 101.0, kind="codex")
    assert ps.visual_state("%1") == "working"
    assert ps.visual_reason("%1") == "tool_call_observed"


def test_visual_state_tool_extractor_failure_is_nonfatal(monkeypatch):
    from observatory import history_extractors

    def _extractors_for(_kind):
        def _boom(_lines):
            raise RuntimeError("parser failed")
        return _boom, None

    monkeypatch.setattr(history_extractors, "extractors_for", _extractors_for)
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    screen = {"text": "baseline"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    ps.mark_prompt_submitted("%1", 100.0, "baseline")

    screen["text"] = "baseline\n  Bash(pytest -q)"
    ps.update("%1", 101.0, kind="codex")
    assert ps.visual_state("%1") == "thinking"
    assert ps.visual_reason("%1") == "prompt_echo_observed"


def test_visual_state_processing_asking_reprompt_timeout_and_exit(monkeypatch):
    from observatory import config
    monkeypatch.setattr(config, "THINKING_TIMEOUT_S", 5.0)
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    screen = {"text": "esc to interrupt"}
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: screen["text"])
    ps = holo_terminal.PaneState()
    assert ps.update("%1", 1.0) == "PROCESSING"
    assert ps.visual_state("%1") == "working"
    screen["text"] = "Do you want to proceed? (y/n)"
    assert ps.update("%1", 2.0) == "ASKING"
    assert ps.visual_state("%1") == "waiting"
    ps.mark_prompt_submitted("%1", 3.0, screen["text"])
    assert ps.visual_state("%1") == "thinking"
    screen["text"] = "settled"
    ps.update("%1", 9.0)
    assert ps.visual_state("%1") == "idle"
    assert ps.visual_reason("%1") == "thinking_timeout"
    ps.update("%1", 10.0, dead=True)
    assert ps.visual_state("%1") == "exited"


# A finished claude turn whose REPLY quotes y/n tokens and a dialog question mid-sentence,
# above the idle composer (the shape that read "asking you" for hours on run 2026-11-15_0003
# and kept the train's autoclose skipping the pane as busy). Synthetic text, same shape.
_IDLE_REPLY_QUOTING_PROMPTS = "\n".join([
    "● I fixed the header column and committed it.",
    "",
    '  A header like "paid (yes/no)", "online (y/n)" or "status" no longer answers for the',
    '  row. "generate (yes/no)" and "yes/no" still say no. The CLI asked: Do you want to',
    "  create the fixture? and I picked yes.",
    "",
    "✻ Crunched for 14s · done 8:30 PM",
    "─" * 60,
    "❯ ",
    "─" * 60,
    "  ⏵⏵ bypass permissions on (shift+tab to cycle)",
])


@pytest.mark.parametrize("screen", [
    "Do you want to proceed? (y/n)",
    "rate limit reached. Continue? [y/N]",
    "Allow this command? (y/n)\n",
    "Do you want to continue? [Y/n] ",
    "Overwrite? (yes/no): ",
    "Proceed (y/n)? ",
    "│ Continue? (y/n)          │",
    "? Do you want to continue (Y/n)",
    "  Do you want to create snake_zq.py?\n  ❯ 1. Yes\n    2. No",
    "│ Do you want to make this edit to a.py?",
    "Would you like to proceed?",
])
def test_asking_still_reads_real_prompts(screen):
    assert holo_terminal.is_prompt(screen)


@pytest.mark.parametrize("screen", [
    _IDLE_REPLY_QUOTING_PROMPTS,
    '  So "generate (yes/no)", "wanted" and "yes/no" still say no.',
    "● I checked whether it shows (y/n) prompts anywhere.",
    "The CLI asked: Do you want to create snake_zq.py? and it was answered.",
    "Hi — what would you like to work on?",
])
def test_asking_ignores_prompt_words_quoted_in_prose(screen):
    assert not holo_terminal.is_prompt(screen)


def test_idle_reply_quoting_yes_no_settles_idle_not_asking(monkeypatch):
    from observatory import config
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: [])
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: _IDLE_REPLY_QUOTING_PROMPTS)
    ps = holo_terminal.PaneState()
    assert ps.update("%1", 1.0, kind="claude") != "ASKING"
    later = 1.0 + config.IDLE_MS / 1000.0 + 1.0
    assert ps.update("%1", later, kind="claude") == "IDLE"
    assert ps.visual_state("%1") != "waiting"


def test_prompt_hook_only_after_confirmed_enter(monkeypatch, captured_sends):
    events = []
    monkeypatch.setattr(actions, "_prompt_submitted_hook", lambda *args: events.append(args))
    monkeypatch.setattr(actions, "_pending_prompt_baselines", {})
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    monkeypatch.setattr(holo_terminal, "capture", lambda *a, **k: "baseline")
    assert actions.send_to_pane_by_id("%18", text="hello", enter=False)["ok"]
    assert events == []
    assert actions.send_to_pane_by_id("%18", key="enter")["ok"]
    assert len(events) == 1 and events[0][0] == "%18"
    # Navigation/control keys do not create a prompt latch.
    actions.send_to_pane_by_id("%18", key="escape")
    assert len(events) == 1


def test_live_page_renders():
    r = _get("/")
    assert r.status_code == 200
    body = r.text.lower()
    assert "agent observatory" in body
    assert "live" in body and "term-list" in body


def test_closed_page_renders():
    r = _get("/closed")
    assert r.status_code == 200
    assert "agent observatory" in r.text.lower()


def test_gallery_page_renders():
    r = _get("/gallery")
    assert r.status_code == 200
    body = r.text.lower()
    assert "agent observatory" in body
    assert "holo-deck" in body
    assert "startgallery" in body
    assert "cli gallery" in body


def test_gcg_gallery_page_renders():
    r = _get("/gcg-gallery")
    assert r.status_code == 200
    body = r.text.lower()
    assert "agent observatory" in body
    assert "gcg-deck" in body
    assert "startgcggallery" in body
    assert "hologramchat" in body
    assert ">hgc gallery<" in body


def test_endpoint_send_by_pane_id_sends_when_present(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = _post("/api/pane/%18/send", {"pane_id": "%18", "text": "ok", "enter": False})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert captured_sends == [("%18", b"ok")]


def test_endpoint_send_by_pane_id_refused_when_absent(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%1"))
    r = _post("/api/pane/%18/send", {"pane_id": "%18", "text": "ok", "enter": True})
    assert r.status_code == 409
    assert r.json()["ok"] is False
    assert captured_sends == []


def test_endpoint_send_falls_back_to_addr_identity(monkeypatch, captured_sends):
    # No pane_id in the body -> the addr path param IS the identity; the existence gate
    # still applies (refused 409 when that pane isn't live).
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%1"))
    r = _post("/api/pane/%18/send", {"text": "x"})
    assert r.status_code == 409
    assert r.json()["ok"] is False
    assert captured_sends == []


def test_endpoint_close_kills_when_present(monkeypatch, captured_kills):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = _post("/api/pane/%18/close", {"pane_id": "%18"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert captured_kills == [("%18", True)]


def test_endpoint_close_refused_when_absent(monkeypatch, captured_kills):
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%1"))
    r = _post("/api/pane/%18/close", {"pane_id": "%18"})
    assert r.status_code == 409
    assert r.json()["ok"] is False
    assert captured_kills == []


def test_endpoint_close_uses_path_when_no_body_pane_id(monkeypatch, captured_kills):
    # pane_id may come from the path; %18 url-encodes to %2518 and decodes back server-side.
    monkeypatch.setattr(holo_terminal, "list_panes", _present("%18"))
    r = _post("/api/pane/%2518/close", {})
    assert r.status_code == 200
    assert captured_kills == [("%18", True)]


# ---- self-check: the AST write scanner is functional ----------------------------

def test_self_check_write_scanner_still_bans_in_all_files():
    """The self-check scans for write-mode opens/os-mutations/shutil/Path.write_*.
    A synthetic write-mode open() is caught in any file; the real actions.py is clean."""
    import importlib
    from pathlib import Path
    app = importlib.import_module("app")
    WRITE = 'open("x.txt", "w")\n'
    p_act = Path("observatory/actions.py")
    # write-mode open is caught
    assert app._scan_ast_for_mutation(p_act, WRITE)
    # real ptyd-backed actions.py has no file writes -> clean
    real = Path(app._PKG_ROOT / "observatory" / "actions.py").read_text(encoding="utf-8")
    assert not app._scan_ast_for_mutation(p_act, real)
