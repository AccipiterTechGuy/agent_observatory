"""``--text-file`` — long text into a role command without the command line.

On Windows every role command is a ``bin/<role>.cmd`` launcher, and cmd.exe cuts a command line
at 8,191 characters (and re-parses embedded quotes), so a long verdict could not be filed at all.
``--text-file <path>`` (``-`` = stdin) stands in for any text argument; the dispatcher reads the
text from the file. These tests run the REAL launcher (its ``.cmd`` twin on Windows, via the
conftest swap), so on Windows CI they are the end-to-end proof; a command line WITHOUT the flag
is pinned byte for byte against the old bash dispatcher by ``test_role_cli_parity.py``.

The briefings name the flag only where the launcher is a ``.cmd`` — the Linux/macOS briefings
are the goldens and stay byte-identical.
"""
from __future__ import annotations

import subprocess
import sys
import types

import pytest

from common import role_cli
from common.role_cli import TEXT_FILE_FLAG
import observatory.platform as obs


@pytest.fixture
def run(tmp_path):
    """A run dir with a real frozen dispatcher + ``bin/coder`` and ``bin/supervisor`` launchers."""
    run_dir = tmp_path / "run"
    bindir = run_dir / "bin"
    bindir.mkdir(parents=True)
    script = role_cli.install_lib(bindir)
    for role, name in (("coder", "Coder"), ("supervisor", "Supervisor")):
        role_cli.write_launcher(
            bindir / role, script=script, kind="train",
            flags=(("--obs-root", str(tmp_path / "obs")), ("--dir", str(run_dir)),
                   ("--role", role), ("--name", name)))

    def call(role, *args, stdin=None):
        return subprocess.run([str(bindir / role), *args], input=stdin, capture_output=True)

    def entries():
        log = run_dir / "log.md"
        return log.read_bytes().decode("utf-8") if log.exists() else ""

    return types.SimpleNamespace(dir=run_dir, call=call, entries=entries, tmp=tmp_path)


def _body(entries: str) -> str:
    """The text after ``[<iso>] <name> (<role>): `` of the ONE entry in the log."""
    head, sep, rest = entries.partition("): ")
    assert sep and head.startswith("["), entries[:200]
    return rest


def test_a_verdict_far_over_the_cmd_line_cap_is_filed_whole(run):
    """20,000 characters — well past cmd.exe's 8,191 — with the characters cmd.exe mangles."""
    reason = ('quote " amp & pipe | caret ^ pct %PATH% bang ! ünïcode — ' * 400)[:20000]
    (run.tmp / "verdict.txt").write_bytes(reason.encode("utf-8"))
    r = run.call("supervisor", "verdict", "PASS", TEXT_FILE_FLAG, str(run.tmp / "verdict.txt"))
    assert r.returncode == 0, r.stderr
    assert _body(run.entries()) == f"DECISION: PASS — {reason}\n"


def test_text_from_stdin_with_crlf_and_trailing_newlines(run):
    r = run.call("coder", "done", TEXT_FILE_FLAG, "-", stdin=b"line one\r\nline two\r\n\r\n")
    assert r.returncode == 0, r.stderr
    assert _body(run.entries()) == "DONE: line one\nline two\n"


@pytest.mark.parametrize("data", [
    "verdict — ünïcode\r\n".encode("utf-16"),            # Windows PowerShell 5.1's `>`
    b"\xfe\xff" + "verdict — ünïcode\r\n".encode("utf-16-be"),
    b"\xef\xbb\xbf" + "verdict — ünïcode\n".encode("utf-8"),   # UTF-8 with a BOM
])
def test_a_byte_order_mark_picks_the_encoding(run, data):
    (run.tmp / "bom.txt").write_bytes(data)
    r = run.call("coder", "log", TEXT_FILE_FLAG, str(run.tmp / "bom.txt"))
    assert r.returncode == 0, r.stderr
    assert _body(run.entries()) == "verdict — ünïcode\n"


@pytest.mark.parametrize("args,expected", [
    (["blocker"], "BLOCKER: {t}"),
    (["log"], "{t}"),
    (["question"], "QUESTION: {t}"),
    (["question", "--operator"], "QUESTION: OPERATOR: {t}"),
])
def test_the_flag_stands_in_for_any_text_argument(run, args, expected):
    (run.tmp / "t.txt").write_text("long text", encoding="utf-8")
    r = run.call("coder", *args, TEXT_FILE_FLAG, str(run.tmp / "t.txt"))
    assert r.returncode == 0, r.stderr
    assert _body(run.entries()) == expected.format(t="long text") + "\n"


def test_supervisor_rulings_take_the_flag_after_their_options(run):
    (run.tmp / "q.txt").write_text("may the card drop the macOS leg?\n", encoding="utf-8")
    r = run.call("supervisor", "blocker-hold", "--to", "SU", TEXT_FILE_FLAG, str(run.tmp / "q.txt"))
    assert r.returncode == 0, r.stderr
    assert _body(run.entries()) == ("ADJUDICATION: HOLD (ruling goes to SU) — "
                                    "may the card drop the macOS leg?\n")


def test_an_empty_file_counts_as_no_text(run):
    (run.tmp / "empty.txt").write_bytes(b"\n")
    assert run.call("coder", "log", TEXT_FILE_FLAG, str(run.tmp / "empty.txt")).returncode == 0
    assert _body(run.entries()) == "(no text)\n"
    r = run.call("coder", "done", TEXT_FILE_FLAG, str(run.tmp / "empty.txt"))
    assert r.returncode == 2 and b"usage: done" in r.stderr


def test_an_unreadable_file_fails_and_logs_nothing(run):
    r = run.call("coder", "done", TEXT_FILE_FLAG, str(run.tmp / "no-such.txt"))
    assert r.returncode == 1
    assert b"cannot read --text-file" in r.stderr and b"no-such.txt" in r.stderr
    assert run.entries() == ""


@pytest.mark.parametrize("tail", [[], [""]])
def test_the_flag_without_a_path_is_a_usage_error(run, tail):
    r = run.call("coder", "done", TEXT_FILE_FLAG, *tail)
    assert r.returncode == 2
    assert r.stderr == b"train: --text-file needs a file path (or - for stdin)\n"
    assert run.entries() == ""


# ---- the briefings and nudges name the flag only where the launcher is a .cmd ----------------

def _ctx(run_dir: str):
    from conveyor_engine.loop import RunContext
    return RunContext(run_id="2026-11-01_0001", run_dir=run_dir, workspace="/ws",
                      branch="train/2026-11-01_0001", base="master")


@pytest.mark.parametrize("os_name", ["linux", "darwin"])
def test_posix_briefings_and_nudges_carry_no_long_text_note(monkeypatch, os_name):
    monkeypatch.setattr(obs, "current_os", lambda: os_name)
    assert role_cli.long_text_note("/r/bin/coder") == ""
    assert role_cli.long_text_hint() == ""


def test_windows_briefings_and_nudges_name_the_flag(monkeypatch):
    from conveyor_engine import briefings
    monkeypatch.setattr(obs, "current_os", lambda: "windows")
    card = {"slug": "c", "title": "c", "spec": "s"}
    ctx = _ctx("C:\\r")
    for role, render in (
            ("coder", lambda: briefings.render_co_briefing(card, ctx)),
            ("auditor", lambda: briefings.render_au_briefing(card, ctx)),
            ("supervisor", lambda: briefings.render_su_briefing(card, ctx, merge_enabled=False))):
        text = render()
        note = role_cli.long_text_note(f"C:\\r\\bin\\{role}.cmd")
        assert note and text.endswith(note), role
        assert f"`C:\\r\\bin\\{role}.cmd verdict NEEDS_FIX --text-file <path>`" in note
        assert "8,191" in note
    assert "--text-file <path>" in role_cli.long_text_hint()
    assert briefings.adjudication_prompt(ctx, "x").endswith(role_cli.long_text_hint())
    assert "\n" not in role_cli.long_text_hint()          # a typed nudge stays one line


def test_the_frozen_copy_runs_the_flag_on_this_interpreter(run):
    """The flag lives in the dispatcher the run froze at creation — no import beyond stdlib."""
    lib = run.dir / "bin" / role_cli.LIB_DIR / role_cli.SCRIPT_NAME
    assert TEXT_FILE_FLAG.encode() in lib.read_bytes()
    (run.tmp / "t.txt").write_text("x" * 9000, encoding="utf-8")
    r = subprocess.run([sys.executable, "-I", "-B", str(lib), "train", "--dir", str(run.dir),
                        "--role", "coder", "--name", "Coder", "blocker", TEXT_FILE_FLAG,
                        str(run.tmp / "t.txt")], capture_output=True)
    assert r.returncode == 0, r.stderr
    assert _body(run.entries()) == "BLOCKER: " + "x" * 9000 + "\n"
