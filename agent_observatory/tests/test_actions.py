"""The WRITE surface (observatory/actions.py) is safe + gated.

Covers:
  * pane-id existence gate: a send is REFUSED unless the pane id is still present
    (no input bytes are sent when refused);
  * a successful send issues exactly the expected ptyd input bytes;
  * the fixed key allowlist rejects arbitrary keys;
  * spawn_agent_pane rejects a non-claude/codex agent;
  * the startup self-check is tight: write-opens are banned in all files;
  * the POST /api/pane/{addr}/send endpoint maps the gate to 200 / 409 / 400.

We never hit ptyd: `actions.ptyd_client.input`/`spawn` and `holo_terminal.list_panes` are monkeypatched.
"""
from __future__ import annotations

import asyncio
import os

from pathlib import Path

import pytest

from observatory import actions, holo_terminal


@pytest.fixture
def captured_sends(monkeypatch):
    """Capture every ptyd_client.input(sid, bytes) call instead of hitting ptyd.

    Returns a list of (sid, data_bytes) tuples — the ptyd write path that replaced
    ptyd input bytes. Also stub `holo_terminal.pane_in_mode` -> False (a raw PTY has no copy-mode;
    the no-op under ptyd ignores it regardless). The pane-id existence gate
    (`holo_terminal.list_panes`) reports the target pane as live by default.
    """
    sends = []
    def _fake_input(sid, data, source=None, atomic=False):
        # `source` declares human provenance and `atomic` says whether these bytes are one
        # composer message or keystrokes — both are ptyd input-ledger contract
        # (pty_terminal/ptyd/input_ledger.py). Accepted and ignored here: these tests are about
        # WHAT bytes reach the PTY, and the double must not drift from the real signature.
        sends.append((sid, data))
        return {"ok": True}
    monkeypatch.setattr(actions.ptyd_client, "input", _fake_input)
    monkeypatch.setattr(holo_terminal, "pane_in_mode", lambda target: False)
    monkeypatch.setattr(holo_terminal, "list_panes",
                        lambda: [{"addr": "shared:5.1", "pane_id": "shared:5.1", "command": "claude"}])
    # The send funnel's pop-up guard (2026-11-12) reads the screen before every AUTOMATED write and
    # refuses one it cannot read; this fake pane's screen is readable and shows no pop-up.
    monkeypatch.setattr(holo_terminal, "capture_checked", lambda target, lines=None: "")
    return sends


# ---- pane-id existence gate -------------------------------------------------

def test_send_refused_when_pane_gone(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [])   # pane closed
    r = actions.send_to_pane_by_id("shared:5.1", text="hello", enter=True)
    assert r["ok"] is False and r["sent"] is False
    assert "no longer exists" in r["error"]
    assert captured_sends == []           # CRUCIAL: nothing was typed


def test_send_refused_without_pane_id(captured_sends):
    r = actions.send_to_pane_by_id("", text="hi")
    assert r["ok"] is False and "pane_id required" in r["error"]
    assert captured_sends == []


# ---- successful send --------------------------------------------------------

def test_send_text_with_enter_issues_expected_keys(captured_sends):
    r = actions.send_to_pane_by_id("shared:5.1", text="echo hi", enter=True)
    assert r["ok"] is True and r["sent"] is True
    assert captured_sends == [
        ("shared:5.1", b"echo hi"),
        ("shared:5.1", b"\r"),
    ]


def test_send_text_without_enter(captured_sends):
    r = actions.send_to_pane_by_id("shared:5.1", text="partial")
    assert r["ok"] is True
    assert captured_sends == [("shared:5.1", b"partial")]


def test_send_control_key(captured_sends):
    r = actions.send_to_pane_by_id("shared:5.1", key="ctrl-c")
    assert r["ok"] is True
    assert captured_sends == [("shared:5.1", b"\x03")]


def test_send_key_sequence(captured_sends):
    r = actions.send_to_pane_by_id("shared:5.1", keys=["down", "down", "enter"])
    assert r["ok"] is True
    assert captured_sends == [
        ("shared:5.1", b"\x1b[B"),
        ("shared:5.1", b"\x1b[B"),
        ("shared:5.1", b"\r"),
    ]


# ---- key allowlist ----------------------------------------------------------

def test_disallowed_key_refused(captured_sends):
    r = actions.send_to_pane_by_id("shared:5.1", key="kill-server")
    assert r["ok"] is False and "key not allowed" in r["error"]
    assert captured_sends == []


def test_nothing_to_send_refused(captured_sends):
    r = actions.send_to_pane_by_id("shared:5.1")
    assert r["ok"] is False and "nothing to send" in r["error"]


# ---- spawn agent pane -------------------------------------------------------

def test_spawn_agent_rejects_unknown_agent():
    r = actions.spawn_agent_pane("rm-rf")
    assert r["ok"] is False and "claude|codex" in r["error"]


def test_spawn_agent_rejects_unknown_split():
    r = actions.spawn_agent_pane("codex", split="kill-server")
    assert r["ok"] is False and "split must be" in r["error"]


def test_spawn_agent_uses_ptyd_with_configured_argv(monkeypatch):
    """Default spawn goes through ptyd_client.spawn with the CONFIGURED argv + cwd
    (the client never supplies argv). ptyd has no window layout, so
    `split` is accepted for API compat but ignored.
    """
    spawns = []
    from observatory import config
    def _fake_spawn(argv, cwd, **kw):
        spawns.append((list(argv), cwd, kw))
        return {"id": "ptyd-codex-1", "label": kw.get("label")}
    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    r = actions.spawn_agent_pane("codex")          # default split == "vertical" (ignored)
    assert r["ok"] is True and r["agent"] == "codex"
    assert r["pane_id"] == "ptyd-codex-1" and r["output"] == "ptyd-codex-1"
    assert len(spawns) == 1, "exactly one ptyd spawn; no extra layout call"
    argv, cwd, kw = spawns[0]
    # the configured argv (never client-supplied), with argv[0] RESOLVED for this OS — a bare
    # `codex` is not spawnable on Windows, where the CLI ships as a .cmd shim.
    assert argv == config.agent_argv("codex")
    # The flags are untouched — compared against the EFFECTIVE declared argv (config.spawn_argv),
    # not the raw AGENT_ARGV literal. Since 4a8712f an operator may override a spawn command per CLI
    # (Settings -> Agent spawn commands) and spawn_argv returns that override instead of the table,
    # so pinning the literal here asserted "the operator has configured nothing", which is not this
    # test's claim: what it checks is that `actions` passes the declared tail through unmangled.
    assert argv[1:] == list(config.spawn_argv("interactive", "codex"))[1:]
    assert cwd == config.AGENT_SPAWN_CWD
    # Panes spawn at the configured geometry. rows is deliberately tall (PANE_SPAWN_ROWS) so a
    # code write taller than the old 34-row screen no longer scrolls off before the history sweep.
    assert (kw["label"] == "codex"
            and kw["cols"] == config.PANE_SPAWN_COLS
            and kw["rows"] == config.PANE_SPAWN_ROWS)


def test_spawn_grok_uses_ptyd_with_configured_argv(monkeypatch, tmp_path):
    """The + Grok button: "grok" is in the AGENT_ARGV allowlist and spawns via ptyd with the
    configured argv (the official xAI grok binary), labelled "grok"."""
    from observatory import config
    assert "grok" in config.AGENT_ARGV, "grok must be in the AGENT_ARGV spawn allowlist"
    # A fake grok first on PATH: the resolution is proven on a machine without grok too.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / ("grok.cmd" if os.name == "nt" else "grok")
    fake.write_text("@exit /b 0\r\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n",
                    encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    for var in ("GROK_BIN", "OBSERVATORY_GROK_BIN"):
        monkeypatch.delenv(var, raising=False)
    spawns = []
    def _fake_spawn(argv, cwd, **kw):
        spawns.append((list(argv), kw.get("label")))
        return {"id": "ptyd-grok-1", "label": kw.get("label")}
    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    r = actions.spawn_agent_pane("grok")
    assert r["ok"] is True and r["agent"] == "grok" and r["pane_id"] == "ptyd-grok-1"
    argv, label = spawns[0]
    # ROUND-3 FIX: this used to assert the RAW AGENT_ARGV entry, which was `~/.local/bin/grok` —
    # so the test PINNED a hardcoded POSIX path as correct behaviour, and that is precisely how
    # the + Grok button kept its Windows-fatal argv while the crew seam was being fixed.
    assert argv == config.agent_argv("grok")
    assert Path(argv[0]).is_absolute() and Path(argv[0]).name.startswith("grok")
    assert label == "grok"


def test_spawn_qwen_uses_yolo_argv(monkeypatch):
    """The manual + Qwen button always launches the fixed auto-approval argv."""
    from observatory import config
    spawns = []

    def _fake_spawn(argv, cwd, **kw):
        spawns.append((list(argv), cwd, kw.get("label")))
        return {"id": "ptyd-qwen-1", "label": kw.get("label")}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    r = actions.spawn_agent_pane("qwen")
    assert r == {"ok": True, "agent": "qwen", "pane_id": "ptyd-qwen-1",
                 "output": "ptyd-qwen-1"}
    assert spawns == [(config.agent_argv("qwen"), config.AGENT_SPAWN_CWD, "qwen")]
    assert spawns[0][0][1:] == ["--yolo"]                # the auto-approval flag is untouched


def test_spawn_antigravity_uses_skip_permissions_argv(monkeypatch):
    """The manual + Antigravity button launches the fixed autonomous argv."""
    from observatory import config
    spawns = []

    def _fake_spawn(argv, cwd, **kw):
        spawns.append((list(argv), cwd, kw.get("label")))
        return {"id": "ptyd-antigravity-1", "label": kw.get("label")}

    monkeypatch.setattr(actions.ptyd_client, "spawn", _fake_spawn)
    r = actions.spawn_agent_pane("antigravity")
    assert r == {"ok": True, "agent": "antigravity", "pane_id": "ptyd-antigravity-1",
                 "output": "ptyd-antigravity-1"}
    assert spawns == [(config.agent_argv("antigravity"),
                       config.AGENT_SPAWN_CWD, "antigravity")]
    assert spawns[0][0][1:] == ["--dangerously-skip-permissions"]


def test_spawn_agent_window_split_still_spawns_via_ptyd(monkeypatch):
    """split='window' is still a valid (now no-op) split: it spawns the same ptyd PTY
    with no extra layout call (ptyd has no windows/tiling to manage)."""
    spawns = []
    monkeypatch.setattr(actions.ptyd_client, "spawn",
                        lambda argv, cwd, **kw: (spawns.append((list(argv), kw.get("label"))),
                                                 {"id": "ptyd-claude-1"})[1])
    r = actions.spawn_agent_pane("claude", split="window")
    assert r["ok"] is True and r["pane_id"] == "ptyd-claude-1"
    from observatory import config as _cfg
    assert spawns == [(_cfg.agent_argv("claude"), "claude")]   # single spawn, no tiling


# ---- self-check allowlist is TIGHT -----------------------------------------

def test_self_check_is_tight():
    import importlib
    from pathlib import Path
    app = importlib.import_module("app")
    WRITE = 'open("f","w")\n'
    p_act = Path("observatory/actions.py")
    # write-open: banned in all files including actions.py
    assert app._scan_ast_for_mutation(p_act, WRITE)
    # real actions.py (ptyd HTTP, no file writes) scans clean
    real = Path(app._PKG_ROOT / "observatory" / "actions.py").read_text(encoding="utf-8")
    assert not app._scan_ast_for_mutation(p_act, real)


# ---- endpoint: POST /api/pane/{addr}/send -----------------------------------

def _post(path, json_body, monkeypatch=None):
    import importlib
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(path, json=json_body)

    return asyncio.run(_go())


def test_endpoint_refuses_on_gate(monkeypatch, captured_sends):
    monkeypatch.setattr(holo_terminal, "list_panes", lambda: [])   # pane closed
    r = _post("/api/pane/shared:5.1/send", {"pane_id": "shared:5.1", "text": "x", "enter": True})
    assert r.status_code == 409
    assert r.json()["ok"] is False
    assert captured_sends == []


def test_endpoint_sends_on_match(monkeypatch, captured_sends):
    # captured_sends already reports shared:5.1 as live via list_panes; pane_id falls back to addr.
    r = _post("/api/pane/shared:5.1/send", {"text": "ok", "enter": False})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert captured_sends == [("shared:5.1", b"ok")]


# ---- endpoint: POST /api/terminal/new (step 5) ------------------------------

def test_endpoint_terminal_new_rejects_bad_agent():
    r = _post("/api/terminal/new", {"agent": "rm-rf"})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_endpoint_terminal_new_spawns(monkeypatch):
    # Don't actually launch an agent — stub the spawn action.
    from observatory import actions
    seen = {}
    def _stub(agent="claude", split="window"):
        seen["agent"] = agent; seen["split"] = split
        return {"ok": True, "agent": agent, "output": "opened claude pane: shared:9.1"}
    monkeypatch.setattr(actions, "spawn_agent_pane", _stub)
    r = _post("/api/terminal/new", {"agent": "claude"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["agent"] == "claude"
    assert seen["split"] == "window"        # the button opens a NEW window (own number)
