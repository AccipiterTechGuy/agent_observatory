"""Phase A tests: the code_history/ and tool_calls/ writer stores.

Mirror the chat_history reliability guarantees: full-history dedup (no window eviction), size cap,
disabled no-op, and the shared chat_id identity (a pane's chat / code / tool_calls share one id).
"""
from __future__ import annotations
from datetime import datetime, timedelta, timezone

import pytest

from observatory import config
from chat_history import store as ch
from tool_calls import store as TC
from code_history import store as CC

_T0 = datetime(2026, 6, 23, 12, 0, 0, tzinfo=timezone.utc)


def _t(s):
    return _T0 + timedelta(seconds=s)


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", tmp_path / "chat")
    monkeypatch.setattr(config, "CODE_HISTORY_DIR", tmp_path / "code")
    monkeypatch.setattr(config, "TOOL_CALLS_DIR", tmp_path / "tools")
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", True)
    for d in (config.CHAT_HISTORY_DIR, config.CODE_HISTORY_DIR, config.TOOL_CALLS_DIR):
        d.mkdir(parents=True)
    monkeypatch.setattr(ch, "resolve_pane", lambda pid: _pane(pane_id=pid))
    return tmp_path


def _pane(pane_id="pane0001abcd"):
    return {"pane_id": pane_id, "addr": pane_id, "runtime": "claude",
            "command": "claude", "cwd": "/tmp/ws", "created_at": 1.0}


# --- tool_calls --------------------------------------------------------------
def test_tool_call_append_and_exact_dedup(stores):
    pane = _pane()
    assert TC.append_tool_call(pane, {"tool": "Write", "target": "snake.py", "status": "ok"}, now=_t(1))["appended"]
    assert not TC.append_tool_call(pane, {"tool": "Write", "target": "snake.py", "status": "ok"}, now=_t(2))["appended"]
    assert TC.append_tool_call(pane, {"tool": "Bash", "target": "python snake.py"}, now=_t(3))["appended"]
    lines = (config.TOOL_CALLS_DIR / f"{_chat_id(pane)}.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2


def test_tool_call_dedup_survives_beyond_window(stores):
    pane = _pane()
    for i in range(250):
        TC.append_tool_call(pane, {"tool": "Read", "target": f"file{i}.py"}, now=_t(i))
    before = _count_lines(config.TOOL_CALLS_DIR / f"{_chat_id(pane)}.jsonl")
    r = TC.append_tool_call(pane, {"tool": "Read", "target": "file0.py"}, now=_t(9999))   # the first one
    assert r["appended"] == 0
    assert _count_lines(config.TOOL_CALLS_DIR / f"{_chat_id(pane)}.jsonl") == before


def test_tool_call_disabled_noop(stores, monkeypatch):
    monkeypatch.setattr(config, "TOOL_CALLS_ENABLED", False)
    r = TC.append_tool_call(_pane(), {"tool": "Write", "target": "x"}, now=_t(1))
    assert r["appended"] is False and not list(config.TOOL_CALLS_DIR.glob("*.jsonl"))


# --- kimi settle-replace (running render -> settled render = ONE row) --------
def _kimi_pane(pane_id="kimi01abcde"):
    p = _pane(pane_id)
    p["runtime"] = "kimi"
    return p


def _rows(pane):
    import json as _json
    return [_json.loads(l) for l in
            (config.TOOL_CALLS_DIR / f"{_chat_id(pane)}.jsonl").read_text(encoding="utf-8").strip().splitlines()]


def test_kimi_running_row_replaced_by_settled_same_target(stores):
    pane = _kimi_pane()
    assert TC.append_tool_call(pane, {"tool": "Write", "target": "worm.py"}, now=_t(1))["appended"]
    r = TC.append_tool_call(pane, {"tool": "Write", "target": "worm.py", "status": "113 lines"}, now=_t(2))
    assert r["appended"] and r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "113 lines"


def test_kimi_running_row_replaced_by_settled_mid_paint_artifact(stores):
    # the running render can carry a mid-paint trailing artifact: ``python3 - <<'EOF"`` running
    # vs ``python3 - <<'EOF'`` settled (live 2026-07-22) — one wrong trailing char still matches
    pane = _kimi_pane()
    TC.append_tool_call(pane, {"tool": "Bash", "target": "python3 - <<'EOF\""}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "python3 - <<'EOF'",
                                   "status": "import os, pty\nrun ok"}, now=_t(2))
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "import os, pty\nrun ok"


def test_kimi_running_row_replaced_by_settled_truncated_target(stores):
    # the running "$ cmd" line is cut at the screen edge; the settled render shows it in full
    pane = _kimi_pane()
    TC.append_tool_call(pane, {"tool": "Bash", "target": "printf 'q"}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "Bash",
                                   "target": "printf 'q' | timeout 15 script -qec \"python3 w.py\" /dev/null",
                                   "status": "exit=1"}, now=_t(2))
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "exit=1" and rows[0]["target"].startswith("printf 'q'")


def test_kimi_settled_row_is_never_replaced(stores):
    # two genuinely distinct calls sharing a prefix stay distinct
    pane = _kimi_pane()
    TC.append_tool_call(pane, {"tool": "Bash", "target": "printf 'q' | run a", "status": "exit=1"}, now=_t(1))
    TC.append_tool_call(pane, {"tool": "Bash", "target": "printf 'q' | run b", "status": "ok"}, now=_t(2))
    rows = _rows(pane)
    assert len(rows) == 2 and rows[0]["target"] == "printf 'q' | run a"


def test_kimi_latest_running_row_wins(stores):
    # two parallel Bash calls captured mid-run: each settled row replaces ITS running row
    pane = _kimi_pane()
    TC.append_tool_call(pane, {"tool": "Bash", "target": "printf 'q' | timeout"}, now=_t(1))
    TC.append_tool_call(pane, {"tool": "Bash", "target": "{ sleep 3; printf 'q'; } | timeout"}, now=_t(2))
    TC.append_tool_call(pane, {"tool": "Bash", "target": "printf 'q' | timeout 15 run", "status": "fast exit=0"}, now=_t(3))
    TC.append_tool_call(pane, {"tool": "Bash", "target": "{ sleep 3; printf 'q'; } | timeout 15 run", "status": "slow exit=0"}, now=_t(4))
    rows = _rows(pane)
    assert len(rows) == 2
    assert rows[0]["status"] == "fast exit=0" and rows[0]["target"] == "printf 'q' | timeout 15 run"
    assert rows[1]["status"] == "slow exit=0"


def test_kimi_running_row_does_not_replace(stores):
    # an empty-status incoming row is a running render — plain append/dedup, never a replace
    pane = _kimi_pane()
    TC.append_tool_call(pane, {"tool": "Write", "target": "worm.py"}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "Write", "target": "worm.py"}, now=_t(2))
    assert not r["appended"] and not r.get("settled")
    assert len(_rows(pane)) == 1


def test_claude_running_row_appends_untouched(stores):
    # the settle-replace is kimi-gated: a claude pane keeps plain append-dedup semantics
    pane = _pane()
    TC.append_tool_call(pane, {"tool": "Write", "target": "snake.py"}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "Write", "target": "snake.py", "status": "113 lines"}, now=_t(2))
    assert r["appended"] and not r.get("settled")
    assert len(_rows(pane)) == 2


# --- antigravity settle-replace (○ running -> ● settled = ONE row) ------------
def _anti_pane(pane_id="anti01abcde"):
    p = _pane(pane_id)
    p["runtime"] = "antigravity"
    return p


def test_antigravity_running_row_replaced_by_settled_same_target(stores):
    # the hollow ○ render and the filled ● render of one call are ONE row in the log
    pane = _anti_pane()
    TC.append_tool_call(pane, {"tool": "Read", "target": "/sandbox/test_file.txt"}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "Read", "target": "/sandbox/test_file.txt",
                                   "status": "done"}, now=_t(2))
    assert r["appended"] and r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "done"


def test_antigravity_empty_running_target_matches_on_tool_alone(stores):
    # ○ ListPermissions() hides the args; ● ListPermissions(<result>) settles it — the empty
    # running target matches on the tool name alone and adopts the settled target
    pane = _anti_pane()
    TC.append_tool_call(pane, {"tool": "ListPermissions", "target": ""}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "ListPermissions",
                                   "target": "You have read and write access", "status": "done"},
                            now=_t(2))
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["target"] == "You have read and write access"


def test_antigravity_settle_via_source_param_even_with_empty_runtime(stores):
    # the loop's source= is authoritative — a registry entry with an empty runtime must not
    # disable the settle (the 2026-07-22 kimi bug shape, pinned for antigravity too)
    pane = _pane("anti02abcde")
    pane["runtime"] = ""
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo hi"}, now=_t(1), source="antigravity")
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "echo hi", "status": "done"},
                            now=_t(2), source="antigravity")
    assert r.get("settled") and len(_rows(pane)) == 1


def test_antigravity_settled_row_is_never_replaced(stores):
    # two genuinely distinct settled calls stay distinct (a ● row is never replaced)
    pane = _anti_pane()
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo a", "status": "done"}, now=_t(1))
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo a", "status": "done"}, now=_t(2))
    # (second is an exact-hash duplicate — deduped, not replaced)
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo b", "status": "done"}, now=_t(3))
    rows = _rows(pane)
    assert len(rows) == 2 and rows[0]["target"] == "echo a" and rows[1]["target"] == "echo b"


# --- code_history ------------------------------------------------------------
def test_code_change_append_and_dedup(stores):
    pane = _pane()
    assert CC.append_code_change(pane, {"tool": "Write", "file_path": "snake.py", "diff": "def main(): pass"}, now=_t(1))["appended"]
    assert not CC.append_code_change(pane, {"tool": "Write", "file_path": "snake.py", "diff": "def main(): pass"}, now=_t(2))["appended"]
    md = (config.CODE_HISTORY_DIR / f"{_chat_id(pane)}.md").read_text(encoding="utf-8")
    assert "## " in md and "snake.py" in md and "def main(): pass" in md


def test_code_change_disabled_noop(stores, monkeypatch):
    monkeypatch.setattr(config, "CODE_HISTORY_ENABLED", False)
    r = CC.append_code_change(_pane(), {"tool": "Write", "file_path": "x.py", "diff": "y"}, now=_t(1))
    assert r["appended"] is False and not list(config.CODE_HISTORY_DIR.glob("*.md"))


def test_code_change_empty_diff_writes_a_compact_heading_only_section(stores):
    """The antigravity shape: the CLI collapses the body, so diff "" must record a heading-ONLY
    section — no empty fence — and the reseed must round-trip it (no re-append after a restart)."""
    pane = _pane()
    assert CC.append_code_change(pane, {"tool": "Write", "file_path": "worm.py", "diff": ""},
                                 now=_t(1))["appended"]
    md = (config.CODE_HISTORY_DIR / f"{_chat_id(pane)}.md").read_text(encoding="utf-8")
    assert "- Write worm.py" in md and "```" not in md
    # restart simulation: evict the dedup bucket, re-present the same change -> reseed dedups it
    ch.dedup_evict(_chat_id(pane))
    r = CC.append_code_change(pane, {"tool": "Write", "file_path": "worm.py", "diff": ""}, now=_t(2))
    assert not r["appended"] and r["skipped"] == "duplicate"
    assert (config.CODE_HISTORY_DIR / f"{_chat_id(pane)}.md").read_text(encoding="utf-8").count("## ") == 1


# --- shared identity (the 3-way link) ----------------------------------------
def test_chat_code_tools_share_one_chat_id(stores):
    pane = _pane()
    chat = ch.chat_for_pane(pane, now=_t(1))["chat_id"]
    tcid = TC.append_tool_call(pane, {"tool": "Write", "target": "snake.py"}, now=_t(2))["chat_id"]
    ccid = CC.append_code_change(pane, {"tool": "Write", "file_path": "snake.py", "diff": "x"}, now=_t(3))["chat_id"]
    assert chat == tcid == ccid
    # one file per store, all named by the same chat_id
    assert (config.TOOL_CALLS_DIR / f"{chat}.jsonl").exists()
    assert (config.CODE_HISTORY_DIR / f"{chat}.md").exists()


# --- sync_* idempotence (repaint re-send) ------------------------------------
def test_sync_idempotent(stores):
    pane = _pane()
    calls = [{"tool": "Write", "target": "a.py"}, {"tool": "Bash", "target": "ls"}]
    changes = [{"tool": "Write", "file_path": "a.py", "diff": "code"}]
    TC.sync_tool_calls(pane, calls, now=_t(1)); CC.sync_code_changes(pane, changes, now=_t(1))
    for k in range(10):   # repaint re-sends
        TC.sync_tool_calls(pane, calls, now=_t(2 + k)); CC.sync_code_changes(pane, changes, now=_t(2 + k))
    assert _count_lines(config.TOOL_CALLS_DIR / f"{_chat_id(pane)}.jsonl") == 2
    assert (config.CODE_HISTORY_DIR / f"{_chat_id(pane)}.md").read_text(encoding="utf-8").count("## ") == 1


# --- helpers -----------------------------------------------------------------
def _chat_id(pane):
    return ch.chat_for_pane(pane)["chat_id"]


def _count_lines(path):
    return sum(1 for _ in open(path, encoding="utf-8")) if path.exists() else 0


# --- codex settle-replace (validation nro 4, run 2026-07-25_0005) ------------------------------
# Codex renders a tool row ONCE and re-renders it IN PLACE when the result lands (the `• Ran`
# row gains its `└` output; `• Calling` becomes `• Called`; `• Searching the web` becomes
# `• Searched the web`). The two renders are ONE invocation, so codex is armed in
# _SETTLE_SOURCES: the settled row REPLACES the still-running row (empty status) instead of
# appending beside it. This is the collapsible empty-status class — not kimi-R1/AU-F2 (where
# the RUNNING render already carries a status; that class stays parked for the shared card).

def _codex_pane(pane_id="codex01abcd"):
    p = _pane(pane_id)
    p["runtime"] = "codex"
    return p


def test_codex_is_a_settle_source():
    assert "codex" in TC._SETTLE_SOURCES


def test_codex_running_ran_row_replaced_by_its_settled_render(stores):
    """`• Ran read -r line…` stored mid-flight (no `└` yet) is REPLACED by the same row once
    the output renders — one row, not a running→settled pair (the pre-fix pane held 3 rows
    for one bg-terminal invocation)."""
    pane = _codex_pane()
    cmd = 'read -r line; echo "received: $line"'
    assert TC.append_tool_call(pane, {"tool": "Bash", "target": cmd}, now=_t(1),
                               source="codex")["appended"]
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": cmd, "status": "hello"}, now=_t(2),
                            source="codex")
    assert r["appended"] and r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "hello"


def test_codex_calling_becomes_called_one_row(stores):
    """`• Calling codex.list_mcp_resources({})` -> `• Called …` + `└ {json}` folds to ONE row."""
    pane = _codex_pane()
    TC.append_tool_call(pane, {"tool": "codex.list_mcp_resources", "target": "{}"}, now=_t(1),
                        source="codex")
    r = TC.append_tool_call(pane, {"tool": "codex.list_mcp_resources", "target": "{}",
                                   "status": '{"resources": []}'}, now=_t(2), source="codex")
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == '{"resources": []}'


def test_codex_searching_becomes_searched_one_row(stores):
    """`• Searching the web` -> `• Searched the web for <q>`: the running row's EMPTY target
    matches on the tool name alone (the settle rule's empty-target arm)."""
    pane = _codex_pane()
    TC.append_tool_call(pane, {"tool": "WebSearch"}, now=_t(1), source="codex")
    r = TC.append_tool_call(pane, {"tool": "WebSearch", "target": "Python official website",
                                   "status": "Searched the web"}, now=_t(2), source="codex")
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "Searched the web"


def test_codex_two_genuinely_distinct_calls_stay_two_rows(stores):
    """Anti-collapse: two distinct Bash calls (different commands) never fold into one."""
    pane = _codex_pane()
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo one"}, now=_t(1), source="codex")
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo one", "status": "one"},
                        now=_t(2), source="codex")
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo two"}, now=_t(3), source="codex")
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "echo two", "status": "two"},
                            now=_t(4), source="codex")
    assert r.get("settled")
    rows = _rows(pane)
    assert [(row["target"], row["status"]) for row in rows] == [
        ("echo one", "one"), ("echo two", "two")]


# --- settled -> stale-RUNNING leak (validation nro 4 rework #1, live pane 5c116229c82c) --------
# 13 min after the sweep's calls had all settled, one sweep re-parsed a mid-repaint frame and
# re-appended FOUR running rows (empty status) beside their settled rows (codex.list_mcp_resources,
# codex.list_mcp_resource_templates, WaitAgent <uuid>, WebSearch — the last with a DEGRADED empty
# target vs the settled 'Python official documentation'). The settle guard only fires for an
# incoming SETTLED row; an incoming empty-status candidate never dedups (status sits in the
# digest) and never settle-matches, so it plain-appended. The reverse guard: for settle-in-place
# sources, a running candidate that matches an ALREADY-SETTLED row (same tool; target equal,
# either-prefix, or the empty-candidate-target arm) skips — it is the same invocation's stale
# re-render, never a new record.

def test_codex_settled_then_stale_running_never_appends(stores):
    """The auditor's REPRO, verbatim: settled row first, then the same call with status=''
    — the running re-presentation must NOT append (one row per invocation)."""
    pane = _codex_pane()
    assert TC.append_tool_call(pane, {"tool": "codex.list_mcp_resources", "target": "{}",
                                      "status": '{"resources": []}'}, now=_t(1),
                               source="codex")["appended"]
    r = TC.append_tool_call(pane, {"tool": "codex.list_mcp_resources", "target": "{}"},
                            now=_t(2), source="codex")
    assert not r["appended"] and r.get("skipped") == "settled-already"
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == '{"resources": []}'


def test_codex_stale_running_with_degraded_empty_target_skips(stores):
    """Row 24's shape: the settled WebSearch carries the query, the stale running render
    carries NO target — the empty-candidate-target arm matches on the tool name alone."""
    pane = _codex_pane()
    TC.append_tool_call(pane, {"tool": "WebSearch", "target": "Python official documentation",
                               "status": "Searched the web"}, now=_t(1), source="codex")
    r = TC.append_tool_call(pane, {"tool": "WebSearch"}, now=_t(2), source="codex")
    assert not r["appended"] and r.get("skipped") == "settled-already"
    assert len(_rows(pane)) == 1


def test_codex_genuinely_new_call_after_a_settled_one_still_lands(stores):
    """Anti-overreach: a NEW invocation after an old settled row is NOT eaten — its running
    row skips, but its SETTLED render appends (no empty-status row left to replace), so every
    invocation still gets its one settled row."""
    pane = _codex_pane()
    cmd = "python3 probe.py"
    TC.append_tool_call(pane, {"tool": "Bash", "target": cmd, "status": "ok first"},
                        now=_t(1), source="codex")
    r_run = TC.append_tool_call(pane, {"tool": "Bash", "target": cmd}, now=_t(2), source="codex")
    assert not r_run["appended"]                    # the stale-running guard, accepted trade
    r_set = TC.append_tool_call(pane, {"tool": "Bash", "target": cmd, "status": "ok second"},
                                now=_t(3), source="codex")
    assert r_set["appended"]
    rows = _rows(pane)
    assert [(row["target"], row["status"]) for row in rows] == [(cmd, "ok first"), (cmd, "ok second")]


def test_codex_first_invocation_running_row_still_appends(stores):
    """No settled row yet → the running row lands exactly as before (settle-replace's input)."""
    pane = _codex_pane()
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "sleep 5"}, now=_t(1), source="codex")
    assert r["appended"] and not r.get("skipped")
    assert len(_rows(pane)) == 1


def test_default_lane_settled_then_running_is_unchanged(stores):
    """The guard is a settle-source behavior only: the DEFAULT lane (claude) keeps plain
    append-dedup semantics — an empty-status row after a settled one still appends there."""
    pane = _pane("claude01abcd")                    # runtime claude — not a settle source
    TC.append_tool_call(pane, {"tool": "Bash", "target": "echo hi", "status": "hi"}, now=_t(1))
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "echo hi"}, now=_t(2))
    assert r["appended"]
    assert len(_rows(pane)) == 2


# --- qwen (VALIDATION nro 5, run 2026-07-25_0006) -------------------------------------------
def _qwen_pane(pane_id="qwen001abcd"):
    return {"pane_id": pane_id, "addr": pane_id, "runtime": "qwen",
            "command": "qwen", "cwd": "/tmp/ws", "created_at": 1.0}


def test_qwen_is_a_settle_source():
    assert "qwen" in TC._SETTLE_SOURCES


def test_qwen_running_frame_is_replaced_by_its_settled_frame(stores):
    """`⊶  Read small_worm.py` then `✓  Read small_worm.py`: the glyph flip is the SAME
    invocation re-rendered, so the running row gains its status instead of gaining a twin
    (the live pane held 18 rows for 12 calls)."""
    pane = _qwen_pane()
    assert TC.append_tool_call(pane, {"tool": "Read", "target": "small_worm.py"}, now=_t(1),
                               source="qwen")["appended"]
    r = TC.append_tool_call(pane, {"tool": "Read", "target": "small_worm.py", "status": "done"},
                            now=_t(2), source="qwen")
    assert r["appended"] and r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "done"


def test_qwen_screen_truncated_running_shell_collapses_onto_its_settled_row(stores):
    """The residual the extractor cannot normalise away (operator evidence 2026-07-24): qwen cuts
    the running and settled renders of a long Shell command at DIFFERENT columns, so only the
    store's prefix rule can tell they are one call."""
    pane = _qwen_pane()
    TC.append_tool_call(pane, {"tool": "Shell", "target": "rm -- /tmp/qwen_tool_demo.py && test ! -e"},
                        now=_t(1), source="qwen")
    r = TC.append_tool_call(pane, {"tool": "Shell",
                                   "target": "rm -- /tmp/qwen_tool_demo.py && test ! -e /tmp/qwen_tool_demo.py",
                                   "status": "done"}, now=_t(2), source="qwen")
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1
    assert rows[0]["target"].endswith("test ! -e /tmp/qwen_tool_demo.py")


def test_qwen_two_distinct_shell_calls_stay_two_rows(stores):
    """Anti-collapse: two genuinely different commands never merge, settled or not."""
    pane = _qwen_pane()
    for target in ("echo one", "echo two"):
        TC.append_tool_call(pane, {"tool": "Shell", "target": target}, now=_t(1), source="qwen")
        TC.append_tool_call(pane, {"tool": "Shell", "target": target, "status": "done"},
                            now=_t(2), source="qwen")
    rows = _rows(pane)
    assert [(row["target"], row["status"]) for row in rows] == [
        ("echo one", "done"), ("echo two", "done")]


def test_qwen_stale_running_frame_after_settle_never_re_appends(stores):
    """The reverse guard (run 2026-07-25_0005 rework #1) now covers qwen too: a repaint that
    re-presents the ⊶ frame after the call settled must not add a row."""
    pane = _qwen_pane()
    TC.append_tool_call(pane, {"tool": "Read", "target": "a.py"}, now=_t(1), source="qwen")
    TC.append_tool_call(pane, {"tool": "Read", "target": "a.py", "status": "done"}, now=_t(2),
                        source="qwen")
    r = TC.append_tool_call(pane, {"tool": "Read", "target": "a.py"}, now=_t(3), source="qwen")
    assert not r["appended"]                      # the identical frame dies on the hash set
    # …and a re-presentation the hash set CANNOT catch (the repaint cut the target short) dies
    # on the reverse guard itself.
    r2 = TC.append_tool_call(pane, {"tool": "Read", "target": "a."}, now=_t(4), source="qwen")
    assert not r2["appended"] and r2.get("skipped") == "settled-already"
    assert len(_rows(pane)) == 1


def test_qwen_live_sweep_stores_one_row_per_invocation(stores):
    """End-to-end over the extractor: the live pane's 24 rendered frames (12 calls, each painted
    running then settled) must land as exactly 12 rows."""
    from observatory import qwen_tool_call_history as qth
    lines = [
        "   ⊶  Searching 2 patterns…", "   ✓  Searched 2 patterns",
        "   ⊶  Reading small_worm_game.py…", "   ✓  Read small_worm_game.py",
        "   ⊶  Reading 2 files…", "   ✓  Read 2 files",
        "   ⊶  Reading small_worm.py…", "   ✓  Read small_worm.py",
        "   ⊶  WriteFile Writing to mini_worm.py", "   ✓  WriteFile Writing to mini_worm.py",
        '   ⊶  Shell python3 -m py_compile mini_worm.py [in /tmp/ws] [timeout: 120000ms]',
        '   ✓  Shell python3 -m py_compile mini_worm.py [in /tmp/ws]          (0s · timeout 2m)',
        "   ⊶  Searching 2 patterns, reading mini_worm.py, listing .…",
        "   ✓  Searched 2 patterns, read mini_worm.py, listed .",
        "   ⊶  WriteFile Writing to _tool_test_scratch.txt", "   ✓  WriteFile Writing to _tool_test_scratch.txt",
        "   ⊶  Edit _tool_test_scratch.txt", "   ✓  Edit _tool_test_scratch.txt",
        "   ⊶  Shell cat _tool_test_scratch.txt", "   ✓  Shell cat _tool_test_scratch.txt",
        '   ⊶  Shell rm _tool_test_scratch.txt && echo "removed"',
        '   ✓  Shell rm _tool_test_scratch.txt && echo "removed"',
        "   ⊶  Searching '_tool_test_scratch.txt' in .…",
        "   ✓  Searched '_tool_test_scratch.txt' in .",
    ]
    pane = _qwen_pane()
    TC.sync_tool_calls(pane, qth.extract_tool_calls(lines), now=_t(1), source="qwen")
    rows = _rows(pane)
    assert len(rows) == 12, [(r["tool"], r["target"]) for r in rows]
    assert all(r["status"] == "done" for r in rows), rows
    # re-sweeping the same screen changes nothing (idempotent)
    TC.sync_tool_calls(pane, qth.extract_tool_calls(lines), now=_t(2), source="qwen")
    assert len(_rows(pane)) == 12


def test_other_sources_keep_plain_append_dedup(stores):
    """qwen's arming must not reach any other CLI: an unarmed source still appends a settled
    row beside its running row."""
    pane = _pane(pane_id="grok0001abcd")
    TC.append_tool_call(pane, {"tool": "Read", "target": "a.py"}, now=_t(1), source="grok")
    TC.append_tool_call(pane, {"tool": "Read", "target": "a.py", "status": "done"}, now=_t(2),
                        source="grok")
    assert len(_rows(pane)) == 2


def test_qwen_rejected_frame_settles_the_running_row(stores):
    """AU rework #1 (run 2026-07-25_0006), live pane f4fdee4c733e rows 972+980: qwen REJECTED a
    WriteFile ("File … has not been read in this session"), rendering an ASCII `x` frame with the
    raw args JSON. The extractor knew only ⊶/✓, so the running row stayed status-"" for the rest of
    the session. End-to-end: the pair must land as ONE settled row carrying the error."""
    from observatory import qwen_tool_call_history as qth
    pane = _qwen_pane(pane_id="qwenfail0001")
    lines = [
        "   ⊶  WriteFile Writing to tiny_worm.py",
        '   x  WriteFile {"file_path":"/home/user/agent_observatory_v1/sandbox/tiny_worm.py",'
        '"content":"#!/usr/bin/env ',
    ]
    TC.sync_tool_calls(pane, qth.extract_tool_calls(lines), now=_t(1), source="qwen")
    rows = _rows(pane)
    assert len(rows) == 1, rows
    assert (rows[0]["tool"], rows[0]["target"], rows[0]["status"]) == ("WriteFile", "tiny_worm.py",
                                                                      "error")


def test_qwen_rejected_frame_does_not_settle_a_DIFFERENT_running_call(stores):
    """Anti-over-reach: the rejection of one file must not consume another file's running row."""
    from observatory import qwen_tool_call_history as qth
    pane = _qwen_pane(pane_id="qwenfail0002")
    lines = [
        "   ⊶  WriteFile Writing to keep_me.py",
        '   x  WriteFile {"file_path":"/home/user/x/other.py","content":"..."}',
    ]
    TC.sync_tool_calls(pane, qth.extract_tool_calls(lines), now=_t(1), source="qwen")
    rows = _rows(pane)
    assert [(r["target"], r["status"]) for r in rows] == [("keep_me.py", ""), ("other.py", "error")]


def test_qwen_retry_after_a_rejection_is_its_own_row(stores):
    """The real live sequence: rejected write → read the file → write again successfully. The
    settled retry must NOT overwrite the error row (it is already settled) — two invocations,
    two rows."""
    from observatory import qwen_tool_call_history as qth
    pane = _qwen_pane(pane_id="qwenfail0003")
    TC.sync_tool_calls(pane, qth.extract_tool_calls([
        "   ⊶  WriteFile Writing to tiny_worm.py",
        '   x  WriteFile {"file_path":"/home/user/x/tiny_worm.py","content":"a"}',
    ]), now=_t(1), source="qwen")
    TC.sync_tool_calls(pane, qth.extract_tool_calls([
        "   ✓  WriteFile Writing to tiny_worm.py",
    ]), now=_t(2), source="qwen")
    rows = _rows(pane)
    assert [(r["target"], r["status"]) for r in rows] == [("tiny_worm.py", "error"),
                                                          ("tiny_worm.py", "done")]


# --- opencode (VALIDATION nro 6, run 2026-07-26_0001) ---------------------------------------
def _opencode_pane(pane_id="opencode01ab"):
    return {"pane_id": pane_id, "addr": pane_id, "runtime": "opencode",
            "command": "opencode", "cwd": "/tmp/ws", "created_at": 1.0}


def test_opencode_is_a_settle_and_status_growth_source():
    assert "opencode" in TC._SETTLE_SOURCES
    assert "opencode" in TC._STATUS_GROWTH_SOURCES


def test_opencode_bash_status_growth_collapses_to_one_row(stores):
    """The armed defect (operator evidence 2026-07-24, chat_20260724_204114_5b595909.jsonl): the
    SAME `rm` command stored TWICE because its status text grew between sweeps — the `ls` in the
    command repainted `"deleted"` into `"deleted" … 1`. One invocation, one row, final status."""
    pane = _opencode_pane()
    cmd = 'rm /tmp/opencode/demo.py && ls /tmp/opencode/demo.py 2>&1 || echo'
    TC.append_tool_call(pane, {"tool": "Bash", "target": cmd, "status": '"deleted"'},
                        now=_t(1), source="opencode")
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": cmd,
                                   "status": '"deleted"                       1'},
                            now=_t(2), source="opencode")
    assert r["appended"] and r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1
    assert rows[0]["status"] == '"deleted"                       1'
    assert rows[0]["ts"] == TC.timekeeper.now_local_iso(_t(1))   # keeps its own place in time


def test_opencode_status_growth_never_merges_two_different_commands(stores):
    """The card's TRAP: two genuinely different commands that merely share a prefix stay two
    rows — opencode's `$ <cmd>` header is rendered in full, so the match is EXACT-target."""
    pane = _opencode_pane(pane_id="opencode02ab")
    TC.append_tool_call(pane, {"tool": "Bash", "target": "rm a.txt", "status": "gone"},
                        now=_t(1), source="opencode")
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "rm a.txt.bak", "status": "gone too"},
                            now=_t(2), source="opencode")
    assert r["appended"] and not r.get("settled")
    rows = _rows(pane)
    assert [(row["target"], row["status"]) for row in rows] == [
        ("rm a.txt", "gone"), ("rm a.txt.bak", "gone too")]


def test_opencode_clean_single_sweep_call_is_one_row(stores):
    """The `throwaway.txt` case from the same evidence file: a status that settles in ONE sweep
    still yields exactly one row (and its repaint hash-skips)."""
    pane = _opencode_pane(pane_id="opencode03ab")
    call = {"tool": "Bash", "target": "rm throwaway.txt", "status": "removed"}
    assert TC.append_tool_call(pane, dict(call), now=_t(1), source="opencode")["appended"]
    assert not TC.append_tool_call(pane, dict(call), now=_t(2), source="opencode")["appended"]
    assert len(_rows(pane)) == 1


def test_opencode_running_then_settled_bash_is_one_row(stores):
    """The empty-status half: `$ <cmd>` seen before its output rendered, then the settled render.
    Same call, so the running row gains the status instead of gaining a twin."""
    pane = _opencode_pane(pane_id="opencode04ab")
    TC.append_tool_call(pane, {"tool": "Bash", "target": "ls"}, now=_t(1), source="opencode")
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "ls", "status": "a.py"},
                            now=_t(2), source="opencode")
    assert r.get("settled")
    rows = _rows(pane)
    assert len(rows) == 1 and rows[0]["status"] == "a.py"


def test_opencode_running_row_never_replaces_a_prefix_sibling(stores):
    """Exact-target applies to the running→settled direction too: `$ ls` must not be settled by
    `ls -la`'s result (kimi's screen-truncation rule would have matched them)."""
    pane = _opencode_pane(pane_id="opencode05ab")
    TC.append_tool_call(pane, {"tool": "Bash", "target": "ls"}, now=_t(1), source="opencode")
    TC.append_tool_call(pane, {"tool": "Bash", "target": "ls -la", "status": "total 8"},
                        now=_t(2), source="opencode")
    rows = _rows(pane)
    assert [(row["target"], row["status"]) for row in rows] == [("ls", ""), ("ls -la", "total 8")]


def test_status_growth_is_opencode_only(stores):
    """Store isolation: an unarmed settle source (kimi) keeps its own semantics — a settled row
    whose status grows still appends, exactly as before this card."""
    pane = {"pane_id": "kimi0001abcd", "addr": "kimi0001abcd", "runtime": "kimi",
            "command": "kimi", "cwd": "/tmp/ws", "created_at": 1.0}
    TC.append_tool_call(pane, {"tool": "Bash", "target": "rm x", "status": "one"},
                        now=_t(1), source="kimi")
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "rm x", "status": "one two"},
                            now=_t(2), source="kimi")
    assert r["appended"]
    assert len(_rows(pane)) == 2


# --- grok: ONE code-history section per write, across MANY sweeps (validation nro 7, rework #2)

_GROK_FILE = ["#!/usr/bin/env python3", '"""Tiny worm game."""', "", "import random", "",
              "CELL = 20", "ROWS = 18", "", "def main():", "    pass"]


def _grok_box(first, last, *, closed, header=True):
    """One sweep's view of grok's write box: preview rows `first`..`last` (1-based), with the
    ``◆ Creating`` header only while it is still on screen and a closing prose row only when the
    box has ended inside this capture."""
    cap = ["     ◆ Creating worm.py"] if header else []
    for n in range(first, last + 1):
        body = _GROK_FILE[(n - 1) % len(_GROK_FILE)]
        cap.append(f"         {n}  {body}" if body else f"         {n}")
    if closed:
        cap.append("     Created worm.py — a small terminal worm game.")
    return cap


def test_grok_one_code_section_per_write_across_many_sweeps(stores):
    """THE REGRESSION the auditor caught: the code store hashes tool+file+**diff**, so every
    differently-cropped window of the SAME write is a distinct record and they all append — live,
    one 146-line worm_game.py left FOUR sections of 51 / 40 / 24 / 0 rows on a 122x43 pane.
    Replays a realistic sweep sequence through the REAL extractor and the REAL store: a box still
    painting, a box grown but still cut, the whole box, the whole box again (a repaint), a
    scrolled mid-file window, and finally the announcement alone once the preview is gone."""
    from observatory import grok_code_history as gc
    pane = _pane("grokmultisweep")
    sweeps = [
        _grok_box(1, 4, closed=False),                    # still painting — nothing to store yet
        _grok_box(1, 7, closed=False),                    # grown, still cut by the viewport
        _grok_box(1, 10, closed=True),                    # the whole file, box ended -> STORE
        _grok_box(1, 10, closed=True),                    # a repaint of the same frame
        _grok_box(5, 9, closed=True, header=False),       # a scrolled mid-file window
        ["     Created worm.py — a small terminal worm game."],   # preview scrolled away
    ]
    for cap in sweeps:
        CC.sync_code_changes(pane, gc.extract_code_changes(cap), now=_t(0))
    path = CC._path(ch.chat_for_pane(pane, now=_t(0))["chat_id"])
    text = path.read_text(encoding="utf-8")
    assert text.count("- Write worm.py") == 1, text
    body = text.split("```")[1]
    assert body.strip().splitlines()[0].startswith("1  #!")
    assert body.strip().splitlines()[-1].startswith("10  ")     # the whole file, once
    # …and it stays byte-stable through further sweeps of every shape.
    before = path.read_bytes()
    for cap in sweeps + [_grok_box(3, 8, closed=True, header=False)]:
        CC.sync_code_changes(pane, gc.extract_code_changes(cap), now=_t(60))
    assert path.read_bytes() == before


def test_grok_board_geometry_write_leaves_no_partial_code_section(stores):
    """At 122x43 the box never fits, so no sweep ever sees a whole preview. NOTHING is written to
    code history — a crop and an empty body hash differently and would stack up as sections that
    are not the file (the live 51 / 40 / 24 / 0 storm). The write itself is not lost: it is a
    Write row in the TOOL-CALL store."""
    from observatory import grok_code_history as gc, grok_tool_call_history as gt
    pane = _pane("grokboardgeom")
    sweeps = [
        _grok_box(40, 60, closed=False, header=False),    # a mid-file window, header long gone
        _grok_box(61, 80, closed=False, header=False),    # the next window
        ["     worm.py is ready — a small terminal worm game."],
        ["     worm.py is ready — a small terminal worm game."],
    ]
    for cap in sweeps:
        CC.sync_code_changes(pane, gc.extract_code_changes(cap), now=_t(0))
        TC.sync_tool_calls(pane, gt.extract_tool_calls(cap), now=_t(0), source="grok")
    chat_id = ch.chat_for_pane(pane, now=_t(0))["chat_id"]
    assert not CC._path(chat_id).exists() or "- Write worm.py" not in \
        CC._path(chat_id).read_text(encoding="utf-8")
    tools = TC._path(chat_id).read_text(encoding="utf-8").splitlines()
    assert len([l for l in tools if '"worm.py"' in l]) == 1


# --- occurrence ordinals (F2, run 2026-07-26_0005) ---------------------------
# The full-history digest set cannot tell a GENUINE repeat invocation from a repaint of one, so
# three identical calls collapsed into one row (live 2026-07-26: hermes pane 7b84503383db ran
# `echo probe` three times, one row stored; run 2026-07-26_0003: three settled
# `skill python-curses-tui` lines, one row). An extractor that counts the repeats it saw in ONE
# parse may attach the ordinal; every extractor that does not is byte-unaffected.
import hashlib as _hashlib


def _hermes_pane(pane_id="herm01abcdef"):
    p = _pane(pane_id)
    p["runtime"] = "hermes"
    return p


def test_digest_without_an_ordinal_is_byte_identical_to_the_old_formula():
    """THE PIN: no ordinal (and ordinal 1) hashes exactly the string this store always hashed."""
    for tool, target, status in (("Bash", "echo probe", ""),
                                 ("Write", "worm.py", "113 lines"),
                                 ("", "", ""),
                                 ("fetch", "example.com", "[ok]")):
        old = _hashlib.sha1(f"{tool}\x00{target}\x00{status}".encode("utf-8", "replace")).hexdigest()
        assert TC._digest(tool, target, status) == old
        assert TC._digest(tool, target, status, None) == old
        assert TC._digest(tool, target, status, 1) == old
        assert TC._digest(tool, target, status, 2) != old
        assert TC._digest(tool, target, status, 3) not in (old, TC._digest(tool, target, status, 2))


def test_three_genuine_repeats_become_three_rows(stores):
    """The run-0003 repro: 3 settled `skill python-curses-tui` calls, a prose box between → 3 rows."""
    from observatory import hermes_tool_call_history as H
    pane = _hermes_pane()
    screen = [
        "  ┊ 📚 preparing skill_view…",
        "  ┊ 📚 skill     python-curses-tui  0.0s",
        "╭─ ⚕ Hermes ──────────╮",
        "    i see the sandbox already has a curses helper — reusing it.",
        "╰─────────────────────╯",
        "  ┊ 📚 preparing skill_view…",
        "  ┊ 📚 skill     python-curses-tui  0.1s",
        "  ┊ 📚 skill     python-curses-tui  0.0s",
    ]
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen), now=_t(1), source="hermes")
    rows = _rows(pane)
    assert [(r["tool"], r["target"]) for r in rows] == [("skill", "python-curses-tui")] * 3, rows
    # …and the ordinal is a dedup key only: it is never written into the record.
    assert all("occurrence" not in r for r in rows)


def test_a_repaint_of_the_same_three_calls_appends_nothing(stores):
    """The 68%-flood defence stays intact: the next sweep re-presents the same occurrences, gets
    the same ordinals, and every digest is already known."""
    from observatory import hermes_tool_call_history as H
    pane = _hermes_pane()
    screen = ["  ┊ 💻 $         echo probe  0.1s",
              "  ┊ 💻 $         echo probe  0.0s",
              "  ┊ 💻 $         echo probe  0.0s"]
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen), now=_t(1), source="hermes")
    assert len(_rows(pane)) == 3
    for tick in (2, 3, 4):        # the strip keeps re-presenting the whole tail
        TC.sync_tool_calls(pane, H.extract_tool_calls(list(screen)), now=_t(tick), source="hermes")
    assert len(_rows(pane)) == 3


def test_a_repaint_frame_holding_only_call_2_is_skipped(stores):
    """A window that slid past the earlier occurrences renumbers DOWNWARD — onto digests the store
    already holds — so it can only ever skip, never manufacture a row."""
    from observatory import hermes_tool_call_history as H
    pane = _hermes_pane()
    screen = ["  ┊ 💻 $         echo probe  0.1s",
              "  ┊ 💻 $         echo probe  0.0s",
              "  ┊ 💻 $         echo probe  0.0s"]
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen), now=_t(1), source="hermes")
    assert len(_rows(pane)) == 3
    TC.sync_tool_calls(pane, H.extract_tool_calls(["  ┊ 💻 $         echo probe  0.0s"]),
                       now=_t(2), source="hermes")
    assert len(_rows(pane)) == 3
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen[1:]), now=_t(3), source="hermes")
    assert len(_rows(pane)) == 3


def test_a_genuinely_new_fourth_call_still_lands(stores):
    from observatory import hermes_tool_call_history as H
    pane = _hermes_pane()
    screen = ["  ┊ 💻 $         echo probe  0.1s"] * 3
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen), now=_t(1), source="hermes")
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen + ["  ┊ 💻 $         echo probe  0.2s"]),
                       now=_t(2), source="hermes")
    assert len(_rows(pane)) == 4


def test_every_other_cli_still_collapses_identical_calls(stores):
    """DEFAULT OFF: an extractor that emits no ordinal keeps today's behaviour exactly."""
    for source in ("claude", "codex", "kimi", "qwen", "grok", "opencode", "antigravity"):
        pane = _pane(pane_id=f"{source[:4]}0001abcd")
        pane["runtime"] = source
        for tick in (1, 2, 3):
            TC.append_tool_call(pane, {"tool": "Bash", "target": "echo probe", "status": "done"},
                                now=_t(tick), source=source)
        assert len(_rows(pane)) == 1, source


def test_an_unknown_or_malformed_ordinal_is_simply_no_ordinal(stores):
    pane = _hermes_pane("herm02abcdef")
    assert TC.append_tool_call(pane, {"tool": "Bash", "target": "ls", "occurrence": "junk"},
                               now=_t(1), source="hermes")["appended"]
    r = TC.append_tool_call(pane, {"tool": "Bash", "target": "ls"}, now=_t(2), source="hermes")
    assert not r["appended"] and r["skipped"] == "duplicate"
    assert len(_rows(pane)) == 1


def test_ordinals_survive_a_restart_via_the_reseed(stores):
    """The ordinal is not persisted — the reseed recovers it by counting identical rows in file
    order, so a post-restart sweep of the same screen appends nothing."""
    from observatory import hermes_tool_call_history as H
    pane = _hermes_pane()
    screen = ["  ┊ 💻 $         echo probe  0.1s",
              "  ┊ 💻 $         echo probe  0.0s",
              "  ┊ 💻 $         echo probe  0.0s"]
    TC.sync_tool_calls(pane, H.extract_tool_calls(screen), now=_t(1), source="hermes")
    assert len(_rows(pane)) == 3
    ch.dedup_evict(_chat_id(pane))        # ← the restart: the in-memory dedup set is gone
    TC.sync_tool_calls(pane, H.extract_tool_calls(list(screen)), now=_t(2), source="hermes")
    assert len(_rows(pane)) == 3, _rows(pane)


def test_the_reseed_of_a_file_without_repeats_is_the_plain_digest_set(stores):
    """PIN for every other CLI: no repeated row on disk → the rebuilt set is exactly the old one."""
    pane = _pane(pane_id="claude001abc")
    for i, (tool, target) in enumerate((("Read", "a.py"), ("Write", "b.py"), ("Bash", "ls"))):
        TC.append_tool_call(pane, {"tool": tool, "target": target}, now=_t(i), source="claude")
    chat_id = _chat_id(pane)
    ch.dedup_evict(chat_id)
    assert TC._reseed_tool_hashes(chat_id) == {
        TC._digest("Read", "a.py", ""), TC._digest("Write", "b.py", ""), TC._digest("Bash", "ls", "")}
