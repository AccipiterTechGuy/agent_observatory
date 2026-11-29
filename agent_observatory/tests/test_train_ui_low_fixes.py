"""Regressions for the verified low-severity /train board UI bugs
(observatory_bug_report/LOW_CANDIDATES_VERIFIED.md). Runs the real static/train/*.js functions
under node — the same pattern as tests/test_pane_grid_settings.py."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _run_slice(js_file: str, start: str, end: str, body: str):
    """Eval the source slice [start, end) of a static/train module, then run ``body`` (which
    must print JSON) and return the decoded result."""
    harness = (
        "const src=require('fs').readFileSync(process.argv[1],'utf8');"
        f"eval(src.slice(src.indexOf({json.dumps(start)}), src.indexOf({json.dumps(end)}))"
        ".replace(/^export /gm, ''));"   # module keywords are not valid in eval
        + body
    )
    run = subprocess.run([NODE, "-e", harness, str(ROOT / js_file)],
                         capture_output=True, text=True, timeout=30, encoding="utf-8")
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


# ---- TRAINUI-08: markdown headings inside a handoff are kept; the log header is not an entry
def test_parse_log_keeps_hash_lines_inside_an_entry():
    log = "\n".join([
        "# train run 2026-10-16_0001", "",
        "[2026-10-16T10:00:00+03:00] co (coder): DONE: built it",
        "## Changes", "- a.py", "# Notes", "more",
        "[2026-10-16T10:05:00+03:00] au (auditor): DECISION: PASS",
    ])
    out = _run_slice("static/train/run.js", "var LOG_RE", "export function logKind",
                     f"console.log(JSON.stringify(parseLog({json.dumps(log)})));")
    assert len(out) == 2
    assert out[0]["text"] == "DONE: built it\n## Changes\n- a.py\n# Notes\nmore"
    assert out[1]["text"] == "DECISION: PASS"


# ---- TRAINUI-11: every shipped card is either drawn or counted in the "+N shipped" marker
@pytest.mark.parametrize("n,hidden", [(0, 0), (3, 0), (4, 1), (5, 2), (9, 6)])
def test_chain_never_hides_a_shipped_card_without_a_marker(n, hidden):
    out = _run_slice("static/train/tabs.js", "var SHIPPED_SHOWN", "function previousRunsSec",
                     f"const r=splitShipped(Array.from({{length:{n}}},(_, i)=>({{slug:'c'+i}})));"
                     "console.log(JSON.stringify({shown:r.shown.map(c=>c.slug),hidden:r.hidden}));")
    assert out["hidden"] == hidden
    assert len(out["shown"]) + out["hidden"] == n
    assert out["shown"] == [f"c{i}" for i in range(max(0, n - 3), n)]   # the NEWEST three


# ---- TRAINUI-07: a rework is the work sent back to CO (the engine's count) — never a BLOCKER
def test_rework_counts_needs_fix_only():
    log = "\n".join([
        "[2026-10-16T10:00:00+03:00] co (coder): BLOCKER: cannot reach the API",
        "[2026-10-16T10:02:00+03:00] su (supervisor): ADJUDICATION: OVERRULED — keep going",
        "[2026-10-16T10:10:00+03:00] co (coder): DONE: built it",
        "[2026-10-16T10:20:00+03:00] au (auditor): DECISION: NEEDS_FIX — missing test",
        "[2026-10-16T10:30:00+03:00] co (coder): DONE: added the test",
    ])
    out = _run_slice("static/train/run.js", "var LOG_RE", "export function fetchRun",
                     f"const L=parseLog({json.dumps(log)});"
                     "console.log(JSON.stringify({rework:runState(L).rework,"
                     "kinds:L.map(logKind)}));")
    assert out["rework"] == 1
    assert out["kinds"][0] == "fix"     # the BLOCKER row keeps its amber styling


def test_rework_matches_the_engine_lines_and_never_counts_a_blocker():
    log = "\n".join([
        "[2026-10-16T10:00:00+03:00] co (coder): BLOCKER: stuck",
        "[2026-10-16T10:01:00+03:00] su (supervisor): ADJUDICATION: OVERRULED — go on",
        "[2026-10-16T10:10:00+03:00] au (auditor): DECISION: FAIL — broken",
        "[2026-10-16T10:10:05+03:00] conveyor (system): FAIL from auditor — routing back to coder (rework #1)",
        "[2026-10-16T10:20:00+03:00] au (auditor): QUESTION: which port?",
        "[2026-10-16T10:20:05+03:00] conveyor (system): QUESTION from auditor — routing back to coder (rework #2)",
        "[2026-10-16T10:30:00+03:00] au (auditor): DECISION: NEEDS_FIX — test",
        "[2026-10-16T10:30:05+03:00] conveyor (system): NEEDS_FIX from auditor — routing back to coder (rework #3)",
    ])
    out = _run_slice("static/train/run.js", "var LOG_RE", "export function fetchRun",
                     f"console.log(JSON.stringify(reworkCount(parseLog({json.dumps(log)}))));")
    assert out == 3     # the engine's count; the overruled BLOCKER is not one
