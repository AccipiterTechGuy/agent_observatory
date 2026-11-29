"""Item 12 (soldier side) — operator custom commands seam.

The observatory delivers operator-defined commands as the ``WAVEFRONT_CUSTOM_COMMANDS`` JSON env var;
the soldier reads it at boot (``wavefront.commands``), surfaces the names in ``/help``, and runs the
configured line verbatim in its workspace when the operator types ``/<name>``.

These are REAL tests of the seam — parse the exact JSON shape the store emits, look one up, and RUN a
command for its captured output. No model, no ptyd, no network: this is the operator-shortcut path, so
it's independent of the live :8090 server the rest of the HA-T suite needs.
"""
from __future__ import annotations

import json

from holo_army.wavefront import commands as cc


def test_parse_valid_payload():
    raw = json.dumps([
        {"name": "deploy", "command": "make deploy"},
        {"name": "test-quick", "command": "pytest -q"},
    ])
    got = cc.parse(raw)
    assert [(c.name, c.command) for c in got] == [
        ("deploy", "make deploy"), ("test-quick", "pytest -q")]


def test_parse_is_lenient_and_never_raises():
    # empty / None / non-JSON / non-list => [] (== today's behavior, no crash on launch).
    assert cc.parse("") == []
    assert cc.parse(None) == []
    assert cc.parse("{not json") == []
    assert cc.parse(json.dumps({"name": "x", "command": "y"})) == []  # object, not a list


def test_parse_drops_bad_rows():
    raw = json.dumps([
        {"name": "ok", "command": "echo ok"},
        {"name": "", "command": "x"},           # empty name
        {"name": "has space", "command": "x"},   # bad token
        {"name": "noline", "command": ""},        # empty line
        {"name": "ok", "command": "dup"},         # duplicate name
        "not-a-dict",
    ])
    got = cc.parse(raw)
    assert [c.name for c in got] == ["ok"]
    assert got[0].command == "echo ok"


def test_from_env_reads_the_fixed_key():
    payload = json.dumps([{"name": "hello", "command": "echo hi"}])
    got = cc.from_env({"WAVEFRONT_CUSTOM_COMMANDS": payload})
    assert len(got) == 1 and got[0].name == "hello"
    assert cc.from_env({}) == []          # absent var == none


def test_find_by_name():
    cmds = cc.parse(json.dumps([{"name": "build", "command": "make"}]))
    assert cc.find(cmds, "build").command == "make"
    assert cc.find(cmds, "missing") is None


def test_run_executes_in_workspace(tmp_path):
    """A custom command runs verbatim, in the given workspace, and its output is captured."""
    (tmp_path / "marker.txt").write_text("present", encoding="utf-8")
    cmd = cc.CustomCommand(name="ls-here", command="ls && echo done")
    out = cc.run(cmd, tmp_path)
    assert "marker.txt" in out
    assert "done" in out
    assert "(exit 0)" in out


def test_run_reuses_the_thin_denylist(tmp_path):
    """The soldier's bash denylist still applies to a custom command (defense-in-depth)."""
    cmd = cc.CustomCommand(name="danger", command="shutdown now")
    out = cc.run(cmd, tmp_path)
    assert "denylist" in out.lower()
