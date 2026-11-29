"""grok render-churn recording (train card 2026-07-30_0002).

Live evidence from train run 2026-07-29_0007 (grok pane b668d53dd869, coder, 64-minute life):
the run SHIPPED green while the coder's whole contribution went unrecorded. Grok's screen feed
DROPS CHARACTERS under repaint pressure — same file, two captures:

  19:07:15 clean:  ``# Only prunes *proven* stale records: git worktree registrations whose``
  19:16:06 lossy:  ``  Only prun s *proven* stale records: git worktree registrations whose``

Every degraded frame hashes differently, so the append-only code store kept them ALL: 18 blocks /
210 KB for TWO files, shrinking windows (30801 -> 30434 -> ... -> 28233 chars) plus 97/175/224-char
tail fragments. These tests replay that frame storm through the REAL extractor and the REAL store.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from observatory import config
from chat_history import store as ch
from code_history import store as CC
from observatory import grok_code_history as gc
from observatory import grok_tool_call_history as gt

_T0 = datetime(2026, 7, 29, 19, 7, 15, tzinfo=timezone.utc)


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

    def _mk(pid):
        return {"pane_id": pid, "addr": pid, "runtime": "grok",
                "command": "grok", "cwd": "/tmp/ws", "created_at": 1.0}
    monkeypatch.setattr(ch, "resolve_pane", lambda pid: _mk(pid))
    gc_reset = getattr(gc, "_reset_captures", None)
    if gc_reset:
        gc_reset()
    yield _mk("b668d53dd869")
    if gc_reset:
        gc_reset()


# --- the 2026-07-29 frame shapes ---------------------------------------------
# Two files. scripts/repo_hygiene.sh: one clean capture (19:07:15), then character-dropped
# repaints. tests/launch_freshness.sh: a clean capture, then corrupted full repaints, then
# SHRINKING windows (the slide), then bare tail fragments above the closing announcement.

REPO_CLEAN = [
    "#!/usr/bin/env bash",
    "# Only prunes *proven* stale records: git worktree registrations whose",
    "# target directory vanished from disk.",
    "set -euo pipefail",
    'repo_root="$(git rev-parse --show-toplevel)"',
    "git worktree list --porcelain",
    "# deletes only registrations with no directory",
    "exit 0",
]

REPO_LOSSY_1 = [                              # the 19:16:06 capture: chars dropped mid-word
    "#!/usr/bin/env bash",
    "  Only prun s *proven* stale records: git worktree registrations whose",
    "# target dir ctory vanished from disk.",
    "set -euo pipefail",
    'repo_root="$(git rev-parse --show-toplevel)"',
    "git worktree list --porcelain",
    "# del tes only registrations with no directory",
    "exit 0",
]

REPO_LOSSY_2 = [
    "#!/usr/bin/env bash",
    "# Only prunes *proven* stale records: git worktree registrations whose",
    "# target directory vanished fr m disk.",
    "set -euo pipefail",
    'repo_root="$(git rev-parse --show-toplevel)"',
    "git worktree list --porcel in",
    "# deletes only registrations with no directory",
    "exit 0",
]

LAUNCH_CLEAN = [
    "#!/usr/bin/env bash",
    "# Fails when the launch scripts drift from the installer.",
    "set -euo pipefail",
    'tmp="$(mktemp -d)"',
    "trap 'rm -rf \"$tmp\"' EXIT",
    './install.sh --target "$tmp"',
    'diff -u start_suite.sh "$tmp/start_suite.sh"',
    'diff -u stop_suite.sh "$tmp/stop_suite.sh"',
    "# observatory launcher must stay executable",
    'test -x "$tmp/observatory_launch.sh"',
    'echo "launch scripts fresh"',
    "exit 0",
]


def _drop(rows, *edits):
    """A copy of ``rows`` with (lineno, old, new) character-drop edits applied."""
    out = list(rows)
    for n, old, new in edits:
        out[n - 1] = out[n - 1].replace(old, new, 1)
    return out


LAUNCH_LOSSY = [
    _drop(LAUNCH_CLEAN, (2, "drift", "dr ft"), (6, "install", "inst ll")),
    _drop(LAUNCH_CLEAN, (7, "start_suite", "start_su te"), (11, "fresh", "fre h")),
    _drop(LAUNCH_CLEAN, (4, "mktemp", "mkte p"), (10, "observatory_launch", "observatory_launc ")),
    _drop(LAUNCH_CLEAN, (2, "# Fails", "  Fails"), (8, "stop_suite", "st p_suite")),
]


def _creating(path, rows, closed=True):
    """A ``◆ Creating <path>`` box: numbered preview rows below the header."""
    cap = [f"│   ◆ Creating {path}"]
    cap += [f"│       {n}  {body}" for n, body in enumerate(rows, 1)]
    if closed:
        cap.append(f"│   Created {path} — repo maintenance script.")
    return cap


def _announced(path, rows):
    """The closing announcement with only a few numbered rows still above it (tail fragment)."""
    return [f"│       {n}  {body}" for n, body in enumerate(rows, 1)] + \
           [f"     Created {path} — repo maintenance script."]


def _frames():
    """The 18 captures, in sweep order. Every one is a VALID whole-preview record for the
    pre-fix extractor (starts at line 1, box ended in-frame), and every one differs, so the
    append-only store keeps them all."""
    repo, launch = "scripts/repo_hygiene.sh", "tests/launch_freshness.sh"
    return [
        _creating(repo, REPO_CLEAN),                       # 19:07:15 clean
        _creating(launch, LAUNCH_CLEAN),                   # clean
        _creating(repo, REPO_LOSSY_1),                     # 19:16:06 lossy
        _creating(launch, LAUNCH_LOSSY[0]),
        _creating(launch, LAUNCH_LOSSY[1]),
        _creating(repo, REPO_LOSSY_2),
        _creating(launch, LAUNCH_CLEAN[:11]),              # the slide begins: shrinking windows
        _creating(launch, LAUNCH_CLEAN[:9]),
        _creating(launch, LAUNCH_CLEAN[:7]),
        _creating(launch, LAUNCH_CLEAN[:5]),
        _creating(launch, LAUNCH_CLEAN[:3]),
        _announced(launch, LAUNCH_CLEAN[:2]),              # tail fragments
        _announced(launch, _drop(LAUNCH_CLEAN[:3], (1, "bash", "b sh"))),
        _announced(launch, _drop(LAUNCH_CLEAN[:2], (2, "drift", "d ift"))),
        _creating(launch, LAUNCH_LOSSY[2]),
        _creating(launch, _drop(LAUNCH_CLEAN[:6], (3, "pipefail", "p pefail"))),
        _announced(launch, _drop(LAUNCH_CLEAN[:3], (3, "euo", "e o"))),
        _creating(launch, LAUNCH_LOSSY[3]),
    ]


def _code_text(pane):
    chat_id = ch.chat_for_pane(pane, now=_t(0))["chat_id"]
    path = CC._path(chat_id)
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_render_churn_storm_collapses_to_one_clean_block_per_file(stores):
    """THE REPRODUCTION. 18 raw frames for 2 files: pre-fix the store holds 18 blocks (shrinking
    windows + corrupted repaints + tail fragments, NO dedup beyond byte-identity). Post-fix they
    collapse to ONE block per file, and the retained text is the CLEAN capture, not the lossy one."""
    pane = stores
    for i, cap in enumerate(_frames()):
        CC.sync_code_changes(pane, gc.extract_code_changes(cap), now=_t(i * 60))
    text = _code_text(pane)
    assert text.count(" - Write scripts/repo_hygiene.sh") == 1, text
    assert text.count(" - Write tests/launch_freshness.sh") == 1, text
    # the retained repo_hygiene.sh block is the clean 19:07:15 capture, NOT the 19:16:06 lossy one
    assert "# Only prunes *proven* stale records: git worktree registrations whose" in text
    assert "prun s" not in text and "dir ctory" not in text and "del tes" not in text
    # the retained launch_freshness.sh block is the whole file, from line 1 to line 12
    assert "1  #!/usr/bin/env bash" in text and "12  exit 0" in text


# --- the settle shapes, one test each ------------------------------------------

def test_a_character_dropped_frame_loses_to_the_clean_capture(stores):
    """Shape (b): the lossy repaint must NOT overwrite the good capture — the extractor
    re-affirms the CLEAN record for the corrupted frame, and the store stays at one block."""
    pane = stores
    CC.sync_code_changes(pane, gc.extract_code_changes(_creating("scripts/repo_hygiene.sh", REPO_CLEAN)),
                         now=_t(0))
    got = gc.extract_code_changes(_creating("scripts/repo_hygiene.sh", REPO_LOSSY_1))
    assert len(got) == 1
    assert "# Only prunes *proven* stale records" in got[0]["diff"]   # the clean body re-affirmed
    assert "prun s" not in got[0]["diff"]
    CC.sync_code_changes(pane, got, now=_t(60))
    assert _code_text(pane).count(" - Write scripts/repo_hygiene.sh") == 1


def test_a_shorter_window_never_replaces_the_full_capture(stores):
    """Shape (a): a shrunk sliding window of the same write is contained in the full capture —
    it appends nothing."""
    pane = stores
    full = _creating("tests/launch_freshness.sh", LAUNCH_CLEAN)
    CC.sync_code_changes(pane, gc.extract_code_changes(full), now=_t(0))
    for rows in (LAUNCH_CLEAN[:9], LAUNCH_CLEAN[:5], LAUNCH_CLEAN[:3]):
        CC.sync_code_changes(pane, gc.extract_code_changes(
            _creating("tests/launch_freshness.sh", rows)), now=_t(60))
    text = _code_text(pane)
    assert text.count(" - Write tests/launch_freshness.sh") == 1
    assert "12  exit 0" in text


def test_a_bare_tail_fragment_never_lands_beside_the_full_capture(stores):
    """Shape (c): the announcement-form fragment (a few numbered rows above ``Created …``) is a
    variant of the held capture and is suppressed."""
    pane = stores
    CC.sync_code_changes(pane, gc.extract_code_changes(
        _creating("tests/launch_freshness.sh", LAUNCH_CLEAN)), now=_t(0))
    CC.sync_code_changes(pane, gc.extract_code_changes(
        _announced("tests/launch_freshness.sh", LAUNCH_CLEAN[:2])), now=_t(60))
    assert _code_text(pane).count(" - Write tests/launch_freshness.sh") == 1


def test_a_later_clean_capture_wins_over_an_earlier_corrupt_one(stores):
    """The churn order is not guaranteed. When the corrupted frame lands FIRST, the clean one is
    the strictly better capture of the same write: it is emitted (and becomes the held best), so
    the best render is never silently dropped either."""
    pane = stores
    CC.sync_code_changes(pane, gc.extract_code_changes(
        _creating("scripts/repo_hygiene.sh", REPO_LOSSY_1)), now=_t(0))
    got = gc.extract_code_changes(_creating("scripts/repo_hygiene.sh", REPO_CLEAN))
    assert "# Only prunes *proven* stale records" in got[0]["diff"]
    CC.sync_code_changes(pane, got, now=_t(60))
    text = _code_text(pane)
    assert "# Only prunes *proven* stale records: git worktree registrations whose" in text
    # and a still-later corrupt frame loses to the clean best
    got = gc.extract_code_changes(_creating("scripts/repo_hygiene.sh", REPO_LOSSY_2))
    assert "fr m disk" not in got[0]["diff"]


def test_a_genuine_rewrite_of_the_same_path_is_never_suppressed(stores):
    """Anti-overreach: settle collapses VARIANTS of one write, not two different writes. A new,
    substantially different body for the same path is a new record and replaces the held best."""
    pane = stores
    CC.sync_code_changes(pane, gc.extract_code_changes(
        _creating("scripts/repo_hygiene.sh", REPO_CLEAN)), now=_t(0))
    rewritten = [
        "#!/usr/bin/env python3",
        '"""Prune stale worktrees, take two."""',
        "import subprocess",
        "def main():",
        "    subprocess.run(['git', 'worktree', 'prune'], check=True)",
        "main()",
    ]
    got = gc.extract_code_changes(_creating("scripts/repo_hygiene.sh", rewritten))
    assert len(got) == 1 and "subprocess" in got[0]["diff"]
    CC.sync_code_changes(pane, got, now=_t(60))
    assert _code_text(pane).count(" - Write scripts/repo_hygiene.sh") == 2


# --- tool-call hardening --------------------------------------------------------

def test_a_separate_write_after_a_settled_prompt_is_not_taken_for_churn(stores):
    """The auditor's anti-overreach probe (NEEDS_FIX): the held best persists across DISTINCT
    writes in the SAME pane. same.py write 1 carries line 5 ``echo = "one"``; the turn settles
    (a bare ❯ prompt frame — the write has left the screen); a SEPARATE write then changes
    line 5 to ``e = "one"``. That second write is one character off the first, so the
    variant-coverage rule would mistake it for repaint churn — the settled frame between them
    is what ends the first write's lifetime. The second write must land as its own block."""
    pane = stores
    path = "same.py"
    v1 = ["import os", "", "def main():", "    pass", '    echo = "one"', "main()"]
    v2 = ["import os", "", "def main():", "    pass", '    e = "one"', "main()"]
    key = pane["pane_id"]
    CC.sync_code_changes(pane, gc.extract_code_changes(_creating(path, v1), pane_key=key),
                         now=_t(0))
    # the intervening settled frame: turn done, bare input prompt, the write gone
    gc.extract_code_changes(["│ ❯ │"], pane_key=key)
    got = gc.extract_code_changes(_creating(path, v2), pane_key=key)
    CC.sync_code_changes(pane, got, now=_t(60))
    text = _code_text(pane)
    second_write_returned_new_line = any('e = "one"' in c["diff"] for c in got)
    second_write_returned_old_line = any('echo = "one"' in c["diff"] for c in got)
    separate_second_write_suppressed = text.count(" - Write same.py") < 2
    assert second_write_returned_new_line
    assert not second_write_returned_old_line
    assert not separate_second_write_suppressed
    assert 'echo = "one"' in text            # …and the first write's block is untouched


def test_churn_within_one_turn_still_collapses_without_a_settled_frame(stores):
    """The settle must NOT become hair-trigger: without an intervening settled frame, a
    one-character-degraded repaint of the same write still loses to the clean capture —
    release happens at turn boundaries, never mid-turn."""
    pane = stores
    path = "same.py"
    clean = ["import os", "", "def main():", "    pass", '    echo = "one"', "main()"]
    lossy = ["import os", "", "def main():", "    pass", '    ech  = "one"', "main()"]
    key = pane["pane_id"]
    CC.sync_code_changes(pane, gc.extract_code_changes(_creating(path, clean), pane_key=key),
                         now=_t(0))
    got = gc.extract_code_changes(_creating(path, lossy), pane_key=key)   # NO settled frame
    CC.sync_code_changes(pane, got, now=_t(60))
    text = _code_text(pane)
    assert text.count(" - Write same.py") == 1
    assert 'echo = "one"' in text and 'ech  = "one"' not in text


def test_a_character_dropped_write_verb_is_still_recognised():
    """The churn drops characters mid-word and renders the hole as a blank cell: ``Cr ated``.
    The filename anchor is unchanged, so the call is recovered — and the recovery is COUNTED."""
    gt._reset_stats()
    rows = gt.extract_tool_calls(["│   ◆ Cr ated fix_churn.py with the patch applied."])
    assert [(t["tool"], t["target"]) for t in rows] == [("Write", "fix_churn.py")]
    assert gt.frame_stats()["degraded_verb_recoveries"] == 1
    gt._reset_stats()
    rows = gt.extract_tool_calls(["◆ Updat d config.py to add the flag."])
    assert [(t["tool"], t["target"]) for t in rows] == [("Edit", "config.py")]


def test_thinned_verb_matching_does_not_open_the_door_to_prose():
    """Anti-overreach: the thinning is a strict subsequence of a known verb with the filename
    anchor intact — ordinary prose still matches nothing."""
    gt._reset_stats()
    assert gt.extract_tool_calls(["Cited notes.txt in the report."]) == []
    assert gt.extract_tool_calls(["I wrote snake.py earlier"]) == []
    assert gt.extract_tool_calls(["Created a plan for the refactor"]) == []
    assert gt.extract_tool_calls(["the config is at settings.py"]) == []


def test_a_frame_too_corrupt_to_parse_is_observable_not_silent(caplog):
    """[[feedback_observability_over_silent_fallback]]: ledger-shaped debris that yields ZERO
    parseable rows is counted in frame_stats() and logged — the drop is visible."""
    import logging
    gt._reset_stats()
    frame = ["┌──────────────┬─────────┐",
             "│ To l         │ Res lt  │",
             "├──────────────┼─────────┤",
             "│ Sea ch too   │ ✅      │",
             "└──────────────┴─────────┘"]
    with caplog.at_level(logging.WARNING, logger=gt.log.name):
        assert gt.extract_tool_calls(frame) == []
    stats = gt.frame_stats()
    assert stats["degraded_ledger_frames"] == 1, stats
    assert any("too corrupt to parse" in r.message for r in caplog.records)
    gt._reset_stats()


def test_a_half_painted_result_cell_is_a_counted_deferral_not_a_silent_drop():
    """The mid-paint skip already defers to the next sweep by design; it is now counted too."""
    gt._reset_stats()
    assert gt.extract_tool_calls(["│ Tool │ Result │", "│ search_replace │ OK ( │"]) == []
    assert gt.frame_stats()["deferred_half_painted"] == 1
    gt._reset_stats()


# --- per-pane settle keying (WANTS_PANE_KEY, operator adjudication 2026-07-30) ------------

#: Pane B's own write of the SAME path: near-identical to pane A's (6 of 7 rows shared — a
#: 'variant' by the settle's coverage rule), but it is B's capture, taken in B's pane.
ROWS_PANE_B = REPO_CLEAN[:6] + ["# deletes only the registrations that prove stale"]


def test_two_grok_panes_same_file_path_each_get_their_own_capture(stores):
    """The auditor's probe: TWO live grok panes in ONE process write the same path with
    near-identical content. Keyed by (tool, file_path) alone, pane B's write is a 'variant' of
    pane A's held best and loses — pane B's code history would show PANE A's block and B's own
    capture would be silently lost. With the pane key in the settle key each pane keeps its own."""
    pane_a = stores
    pane_b = {"pane_id": "5090979a38ab", "addr": "5090979a38ab", "runtime": "grok",
              "command": "grok", "cwd": "/tmp/ws2", "created_at": 2.0}
    CC.sync_code_changes(pane_a, gc.extract_code_changes(
        _creating("scripts/repo_hygiene.sh", REPO_CLEAN),
        pane_key=pane_a["pane_id"]), now=_t(0))
    got_b = gc.extract_code_changes(_creating("scripts/repo_hygiene.sh", ROWS_PANE_B),
                                    pane_key=pane_b["pane_id"])
    CC.sync_code_changes(pane_b, got_b, now=_t(60))
    text_b = _code_text(pane_b)
    assert text_b.count(" - Write scripts/repo_hygiene.sh") == 1
    assert "deletes only the registrations that prove stale" in text_b   # B's OWN capture
    pane_b_received_pane_a_capture = "exit 0" in text_b                  # A's row 8, not B's
    assert not pane_b_received_pane_a_capture
    # …and pane A's own history is untouched by B's write.
    text_a = _code_text(pane_a)
    assert "8  exit 0" in text_a and "prove stale" not in text_a


def test_sweep_hands_the_pane_key_only_to_flagged_extractors(stores, monkeypatch):
    """The contract change: the archiver sweep passes ``pane_key=`` ONLY to an extractor whose
    module declares ``WANTS_PANE_KEY`` (grok). Every other CLI's extractor is called with the
    screen lines ALONE — signature and purity untouched."""
    from runtime import loops
    seen: dict = {}

    def tool_fn(lines):
        return []

    def spy_flagged(lines, **kw):
        seen["flagged"] = kw
        return []
    spy_flagged.__module__ = "observatory.grok_code_history"     # declares WANTS_PANE_KEY

    def spy_plain(lines, **kw):
        seen["plain"] = kw
        return []
    spy_plain.__module__ = "observatory.claude_code_history"     # declares nothing

    monkeypatch.setattr(
        loops.history_extractors_mod, "extractors_for",
        lambda kind: ((tool_fn, spy_flagged) if (kind or "").lower() == "grok"
                      else (tool_fn, spy_plain)))
    loops._sync_code_and_tools("b668d53dd869", "grok", "cap text", stores)
    loops._sync_code_and_tools("claude0000abcd", "claude", "cap text",
                               {"pane_id": "claude0000abcd", "addr": "claude0000abcd"})
    assert seen["flagged"] == {"pane_key": "b668d53dd869"}
    assert seen["plain"] == {}


def test_pane_key_is_the_pane_id_alone_and_stable_across_sweeps(stores, monkeypatch):
    """Pin the invariant the keying rests on: ptyd pane ids are secrets.token_hex(6), NEVER
    reused (closed_session_history.py:28; minted at pty_terminal/ptyd/manager.py:81), so the
    pane key IS the pane id — and NOTHING re-read enters it. A key built from a mutable pane
    field (created_at et al.) would silently change mid-session if that field ever came back
    absent or altered, stranding the held-BEST slot with no test failing: the same
    silent-degradation class this card fixes. Feed the sweep the same pane with its created_at
    altered and then REMOVED: the key must not move."""
    from runtime import loops
    seen: list = []

    def tool_fn(lines):
        return []

    def spy(lines, **kw):
        seen.append(kw.get("pane_key"))
        return []
    spy.__module__ = "observatory.grok_code_history"

    monkeypatch.setattr(loops.history_extractors_mod, "extractors_for",
                        lambda kind: (tool_fn, spy))
    loops._sync_code_and_tools("b668d53dd869", "grok", "cap", stores)
    loops._sync_code_and_tools("b668d53dd869", "grok", "cap", dict(stores, created_at=9999.0))
    altered = dict(stores)
    del altered["created_at"]
    loops._sync_code_and_tools("b668d53dd869", "grok", "cap", altered)
    assert seen == ["b668d53dd869"] * 3
