"""HA-T-0.4 — the core tools on REAL processes (real fs, real git, real grep, real bash).

Per the plan these are deterministic real-I/O asserts (the model is optional here):

  * read_file returns line-number prefixes and honours a window;
  * ls marks directories with '/' and HIDES a .gitignore'd path (+ .git);
  * write_file writes exact bytes;
  * grep returns a hit with a BOUNDED count (system/python grep — ripgrep is absent on this box);
  * bash("echo HA0_4") is captured with exit 0 — but only AFTER the gate approves (exec is gated);
  * a bad read_file teaches (an "error:" string), never a traceback.
"""
from __future__ import annotations

from holo_army.wavefront.gate import Gate
from holo_army.wavefront.tools import ToolContext, build_core_registry
from holo_army.wavefront.tools.search import MAX_HITS


def _ctx(repo, *, approve_exec=True):
    return ToolContext(workspace=repo, gate=Gate(repo, auto_approve_exec=approve_exec))


def _run(reg, name, args, ctx):
    return reg.get(name).handler(args, ctx)


def test_ha_t_0_4_read_file_line_numbers_and_window(repo_fixture):
    repo = repo_fixture({"f.txt": "alpha\nbravo\ncharlie\ndelta\n"})
    reg, ctx = build_core_registry(), _ctx(repo)

    full = _run(reg, "read_file", {"path": "f.txt"}, ctx)
    assert "1\talpha" in full and "3\tcharlie" in full  # line-number prefixes
    assert "(lines 1-4 of 4)" in full

    window = _run(reg, "read_file", {"path": "f.txt", "start": 2, "end": 3}, ctx)
    assert "2\tbravo" in window and "3\tcharlie" in window
    assert "alpha" not in window and "delta" not in window  # window respected


def test_ha_t_0_4_ls_marks_dirs_and_hides_gitignored(repo_fixture):
    repo = repo_fixture({
        ".gitignore": "secret.txt\n",
        "secret.txt": "hidden\n",
        "visible.txt": "shown\n",
        "pkg/mod.py": "x = 1\n",
    })
    reg, ctx = build_core_registry(), _ctx(repo)
    out = _run(reg, "ls", {}, ctx).splitlines()
    assert "pkg/" in out                 # directory marked with '/'
    assert "visible.txt" in out
    assert "secret.txt" not in out       # gitignored path hidden
    assert ".git" not in out             # .git always hidden


def test_ha_t_0_4_write_file_exact_bytes(repo_fixture):
    repo = repo_fixture({"README.md": "old\n"})
    reg, ctx = build_core_registry(), _ctx(repo)
    payload = "line1\nline2\nno-trailing-newline"
    obs = _run(reg, "write_file", {"path": "out/new.txt", "content": payload}, ctx)
    assert "error" not in obs.lower()
    assert (repo / "out" / "new.txt").read_text() == payload  # exact bytes, nested dir created


def test_ha_t_0_4_write_file_recovers_collapsed_escaped_newlines(repo_fixture):
    """A weak local model sometimes emits whole-file content with JSON-style escaped newlines
    (\\n) and a stray wrap-quote, collapsing the file onto ONE physical line — which, behind a
    leading '#', even py_compiles to a do-nothing no-op (observed: a crew's snake.py was 2.6 KB
    of one commented line, and the auditor 'passed' it). write_file must recover the real source."""
    import py_compile

    repo = repo_fixture({"README.md": "old\n"})
    reg, ctx = build_core_registry(), _ctx(repo)
    real = '# game\nimport curses\n\ndef main():\n    x = "hi"\n    return x\n'
    collapsed = real.replace("\n", "\\n") + '"'         # exact failure: escaped NLs + stray quote
    assert "\n" not in collapsed                         # genuinely one physical line

    obs = _run(reg, "write_file", {"path": "snake.py", "content": collapsed}, ctx)
    assert "error" not in obs.lower()
    assert (repo / "snake.py").read_text() == real       # newlines restored, stray quote stripped
    py_compile.compile(str(repo / "snake.py"), doraise=True)  # real code, NOT one big comment

    # Recovery is conservative — a legit one-liner with a single \\n escape is left untouched
    # (below the multi-escape threshold), and a normal multi-line payload is byte-exact.
    one = 'print("a\\nb")'
    _run(reg, "write_file", {"path": "one.py", "content": one}, ctx)
    assert (repo / "one.py").read_text() == one
    normal = "a = 1\nb = 2\n"
    _run(reg, "write_file", {"path": "n.py", "content": normal}, ctx)
    assert (repo / "n.py").read_text() == normal


def test_ha_t_0_4_grep_bounded(repo_fixture):
    # 250 matching lines across the repo; the result count must be capped.
    big = "".join(f"line {i} MATCHME\n" for i in range(250))
    repo = repo_fixture({"big.txt": big, "other.py": "nothing here\n"})
    reg, ctx = build_core_registry(), _ctx(repo)
    out = _run(reg, "grep", {"pattern": "MATCHME"}, ctx)
    hit_lines = [ln for ln in out.splitlines() if "MATCHME" in ln]
    assert len(hit_lines) <= MAX_HITS, f"grep returned {len(hit_lines)} > cap {MAX_HITS}"
    assert "MATCHME" in out and "big.txt" in out  # real hit, workspace-relative path

    miss = _run(reg, "grep", {"pattern": "NEVER_APPEARS_XYZ"}, ctx)
    assert "no matches" in miss.lower()


def test_ha_t_0_4_bash_captured_and_gated(repo_fixture):
    repo = repo_fixture({"x.txt": "y\n"})
    reg = build_core_registry()

    # Gated: with no approval, bash is REFUSED and does NOT run. (The refusal text has read
    # "— bash execution is refused" since fe1a1d78, 2026-07-19 — it no longer says "gated".)
    refused = _run(reg, "bash", {"cmd": "echo HA0_4"}, _ctx(repo, approve_exec=False))
    assert refused.startswith("error:") and "bash execution is refused" in refused
    assert "(exit" not in refused, "a refused command must not have run"

    # Approved: it runs, capturing stdout + exit 0.
    out = _run(reg, "bash", {"cmd": "echo HA0_4"}, _ctx(repo, approve_exec=True))
    assert "HA0_4" in out and "(exit 0)" in out


def test_ha_t_0_4_bad_read_file_teaches(repo_fixture):
    repo = repo_fixture({"real.txt": "ok\n"})
    reg, ctx = build_core_registry(), _ctx(repo)
    obs = _run(reg, "read_file", {"path": "does_not_exist.txt"}, ctx)
    assert obs.startswith("error:") and "not found" in obs
    assert "Traceback" not in obs  # a teaching string, not a stack trace


def test_ha_t_0_4_read_tools_contained_to_workspace(repo_fixture):
    """Auditor finding: read_file/ls/grep must REFUSE absolute paths and ../.. escapes (not read)."""
    repo = repo_fixture({"inside.txt": "safe\n"})
    reg, ctx = build_core_registry(), _ctx(repo)

    # an absolute host path is refused, not read
    leak = _run(reg, "read_file", {"path": "/etc/passwd"}, ctx)
    assert leak.startswith("error:") and "outside the workspace" in leak
    assert "root:" not in leak  # the file's contents never reached the observation

    # a ../.. escape is refused for read_file, ls, and grep
    assert _run(reg, "read_file", {"path": "../../../../etc/passwd"}, ctx).startswith("error:")
    assert _run(reg, "ls", {"path": ".."}, ctx).startswith("error:")
    assert _run(reg, "grep", {"pattern": "root", "path": "/etc"}, ctx).startswith("error:")
    for refused in (
        _run(reg, "ls", {"path": ".."}, ctx),
        _run(reg, "grep", {"pattern": "root", "path": "/etc"}, ctx),
    ):
        assert "outside the workspace" in refused and "Traceback" not in refused

    # a legitimate in-workspace read still works (containment isn't over-broad)
    assert "safe" in _run(reg, "read_file", {"path": "inside.txt"}, ctx)
