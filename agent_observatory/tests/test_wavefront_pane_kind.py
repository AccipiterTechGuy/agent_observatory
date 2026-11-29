"""P1 — the wavefront soldier gets its OWN pane kind (not generic "shell").

Presentation-only seam (no agent-loop / tool / gate / transcript change). The live ptyd
infers only claude/codex/shell from argv[0]; a Holo Army *wavefront* soldier therefore reports
as "shell". The observatory's read/display layer (``holo_terminal``) re-derives a distinct
"wavefront" kind from the soldier's own spawn signature (argv[0]=="wavefront", a ``-m holo_army.wavefront`` launch,
or the ``WAVEFRONT_MODEL`` env marker the wavefront spawner sets) so the grid can give it the brand's
gold accent + mask glyph. claude/codex/shell panes are untouched.

Also pins the interactive-button invariant: ``config.WAVEFRONT_ARGV`` (the "+ Local LLM" spawn
button) is the INTERACTIVE form — no ``--headless`` (that stays on ``WAVEFRONT_CREW_ARGV``).
"""
from __future__ import annotations

from observatory import config, holo_terminal


# --- wavefront argv/env -> agent_kind "wavefront" (the core P1 assertion) -----------

def test_wavefront_argv_infers_wavefront_kind():
    # ptyd reported the generic "shell" (it does not know wavefront); the adapter upgrades it.
    sess = {"argv": ["wavefront"], "agent_kind": "shell"}
    assert holo_terminal._agent_kind_of(sess) == "wavefront"


def test_wavefront_argv_full_config_infers_wavefront_kind():
    # The exact argv the UI button spawns must resolve to "wavefront".
    sess = {"argv": list(config.WAVEFRONT_ARGV), "agent_kind": "shell"}
    assert holo_terminal._agent_kind_of(sess) == "wavefront"


def test_wavefront_python_m_launch_infers_wavefront_kind():
    sess = {"argv": ["python3", "-m", "holo_army.wavefront"], "agent_kind": "shell"}
    assert holo_terminal._agent_kind_of(sess) == "wavefront"


def test_wavefront_env_marker_infers_wavefront_kind():
    # Even a bare interpreter pane is recognised as wavefront via the spawner's WAVEFRONT_MODEL marker.
    sess = {"argv": ["python3"], "agent_kind": "shell", "env": {"WAVEFRONT_MODEL": "gemma4-e4b"}}
    assert holo_terminal._agent_kind_of(sess) == "wavefront"


# --- additive: claude/codex/shell are NOT disturbed ------------------------

def test_non_wavefront_kinds_passthrough():
    assert holo_terminal._agent_kind_of({"argv": ["claude"], "agent_kind": "claude"}) == "claude"
    assert holo_terminal._agent_kind_of({"argv": ["/usr/bin/codex"], "agent_kind": "codex"}) == "codex"
    assert holo_terminal._agent_kind_of({"argv": ["/bin/bash", "-i"], "agent_kind": "shell"}) == "shell"


def test_qwen_argv_gets_first_class_kind():
    assert holo_terminal._agent_kind_of(
        {"argv": ["qwen", "--yolo"], "agent_kind": "shell"}) == "qwen"


def test_antigravity_argv_gets_first_class_kind():
    assert holo_terminal._agent_kind_of({
        "argv": ["agy", "--dangerously-skip-permissions"], "agent_kind": "shell",
    }) == "antigravity"


# --- the grid feed (list_panes_rich) surfaces "wavefront", not "shell" ---------

def test_list_panes_rich_surfaces_wavefront_kind(monkeypatch):
    fixture = [
        {"id": "wavefront1", "label": "gemma4-e4b", "argv": ["wavefront"], "agent_kind": "shell",
         "alive": True, "cols": 120, "rows": 34, "env": {"WAVEFRONT_MODEL": "gemma4-e4b"}},
        {"id": "sh1", "label": "shell-1", "argv": ["/bin/bash", "-i"], "agent_kind": "shell",
         "alive": True, "cols": 80, "rows": 24},
    ]
    monkeypatch.setattr(holo_terminal.ptyd_client, "list_sessions", lambda: list(fixture))
    rows = {r["pane_id"]: r for r in holo_terminal.list_panes_rich()}
    assert rows["wavefront1"]["agent_kind"] == "wavefront"        # the soldier is wavefront, not shell
    assert rows["wavefront1"]["session"] == "gemma4-e4b"      # label stays the MODEL name
    assert rows["sh1"]["agent_kind"] == "shell"           # a real shell is untouched


# --- interactive-button invariant ------------------------------------------

def test_wavefront_argv_is_interactive_no_headless():
    # The UI "+ Local LLM" button spawns the INTERACTIVE soldier (banner + prompt).
    assert "--headless" not in config.WAVEFRONT_ARGV, config.WAVEFRONT_ARGV
    assert config.WAVEFRONT_ARGV[0] == "wavefront"
    # The crew/programmatic path KEEPS --headless (and --yes).
    assert "--headless" in config.WAVEFRONT_CREW_ARGV
    assert "--yes" in config.WAVEFRONT_CREW_ARGV
