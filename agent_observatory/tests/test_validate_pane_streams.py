"""The live 3-stream validation harness (scripts/validate_pane_streams.py).

The harness itself is only exercised for real against a live pane, but its two load-bearing
DECISIONS are pure functions and are pinned here, because both were live-discovered against
codex 0.144.6 and both fail SILENTLY (they make the harness wait forever, or declare a leak-free
run without having checked anything):

* ``_composer_text`` — which part of the screen is the INPUT BOX. codex renders the SUBMITTED
  turn with the same ``›`` glyph as the composer, so only "the LAST ``›`` line" is the composer.
* ``_last_prose_line`` — the completeness anchor for the long-story probe. If it returns chrome,
  the "story captured COMPLETE" check silently passes on a truncated capture.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

_PKG = Path(__file__).resolve().parents[1]
_SCRIPT = _PKG / "scripts" / "validate_pane_streams.py"


@pytest.fixture(scope="module")
def V():
    """Import the harness as a module (it is a script, not a package member)."""
    if str(_PKG) not in sys.path:
        sys.path.insert(0, str(_PKG))
    # The harness reads the store dirs from env at import of observatory.config; point them at a
    # throwaway so importing it here can never touch the live store.
    os.environ.setdefault("OBSERVATORY_CHAT_HISTORY_DIR", "/tmp/_vps_test_chat")
    spec = importlib.util.spec_from_file_location("validate_pane_streams", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    # Register BEFORE exec: @dataclass resolves its annotations through
    # sys.modules[cls.__module__], which is None for an unregistered module.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# A real codex 0.144.6 screen (captured live, run 2026-07-19_0006). Note the THREE `›` lines:
# the submitted turn, a second submitted turn, and the greyed placeholder that IS the composer.
_CODEX_SCREEN = "\n".join([
    "╭──────────────────────────────────────────────────╮",
    "│ >_ OpenAI Codex (v0.144.6)                       │",
    "│ model:       gpt-5.5 high   /model to change     │",
    "╰──────────────────────────────────────────────────╯",
    "• You have 2 usage limit resets available. Run /usage to use one.",
    "› hi",
    "• Hi. What do you want to work on?",
    "› make a small snake game in snake.py",
    "• Working (4s • esc to interrupt)",
    "› Write tests for @filename",
    "  gpt-5.5 high · ~/agent_observatory_v1/.pane_probe/workspace",
])


def test_composer_is_the_LAST_glyph_line_not_the_submitted_turn(V):
    """The submitted turn wears the same ``›`` as the composer — last one wins.

    Without this, `› hi` (already submitted, sitting in the conversation) reads as "still in the
    composer" and the harness retries Enter forever against a pane that is working fine.
    """
    prof = V.PROFILES["codex"]
    composer = V._composer_text(_CODEX_SCREEN, prof)
    assert "Writetestsfor@filename" in composer          # the real composer (the placeholder)
    assert "makeasmallsnakegameinsnake.py" not in composer   # a SUBMITTED turn, not the composer


def test_composer_falls_back_when_the_cli_declares_no_glyph(V):
    """A profile with no composer glyph degrades to the last few lines, never crashes.

    (This used to borrow the opencode profile as its glyph-less example. opencode has since been
    given a real ``┃`` glyph — the live run showed it needs one — so the case is pinned on a
    profile that genuinely still declares none.)
    """
    prof = V.PROFILES["hermes"]
    assert prof.composer_glyph == ""
    out = V._composer_text(_CODEX_SCREEN, prof)
    assert out and "gpt-5.5high" in out


def test_qwen_composer_uses_placeholder_not_submitted_turn(V):
    prof = V.PROFILES["qwen"]
    baseline = "\n".join([
        "*   Type your message or @path/to/file",
        "────────────────────────────────────────",
        "  ➜ workspace · git:(train/x) · MiniMax-M3 high · 0.0% context used",
        "  YOLO mode (shift + tab to cycle)",
    ])
    answered = "\n".join([
        "  > hi",
        "  ◆ Hi! How can I help you today?",
        "────────────────────────────────────────",
        "*   Type your message or @path/to/file",
        "────────────────────────────────────────",
        "  ➜ workspace · git:(train/x) · MiniMax-M3 high · 2.2% context used",
        "  YOLO mode (shift + tab to cycle)",
    ])
    composer = V._composer_text(baseline, prof)
    assert composer == V._composer_text(answered, prof)
    assert "hi" not in composer.lower()


def test_qwen_idle_pattern_distinguishes_finished_from_busy(V):
    import re

    prof = V.PROFILES["qwen"]
    idle = re.compile(prof.idle_pattern)
    assert idle.search("  YOLO mode (shift + tab to cycle)")
    assert not idle.search("  esc to cancel\n  Enter to steer")


def test_short_prompt_needs_the_baseline_not_the_substring(V):
    """`hi` is a SUBSTRING of codex's own placeholder ("Explain t-hi-s codebase").

    This is why `_submitted` accepts "composer == baseline" as sufficient: the substring test
    alone would report a correctly-submitted `hi` as still sitting in the composer, forever.
    """
    prof = V.PROFILES["codex"]
    placeholder = "\n".join(["• Hi there.", "› Explain this codebase", "  gpt-5.5 high · ~/x"])
    composer = V._composer_text(placeholder, prof)
    assert "hi" in composer.lower()          # the collision that breaks the substring test
    assert composer == V._composer_text(placeholder, prof)   # baseline comparison is stable


def test_submitted_returns_true_when_composer_matches_baseline(V, monkeypatch):
    prof = V.PROFILES["codex"]
    screen = "\n".join(["› hi", "• Hi.", "› Explain this codebase", "  gpt-5.5 high · ~/x"])
    baseline = V._composer_text(screen, prof)

    class _Mods:
        class holo_terminal:
            capture = staticmethod(lambda *a, **k: screen)

        class actions:
            send_to_pane_by_id = staticmethod(
                lambda *a, **k: pytest.fail("must not retry Enter on a submitted prompt"))

    assert V._submitted(_Mods, "p1", "hi", prof, baseline) is True


def test_submitted_retries_enter_while_the_prompt_sits_in_the_composer(V):
    """The codex quirk the harness exists for: a swallowed Enter must be re-sent."""
    prof = V.PROFILES["codex"]
    stuck = "\n".join(["• Hi.", "› tell me a long story, several paragraphs", "  gpt-5.5 · ~/x"])
    baseline = "\n".join(["› Explain this codebase", "  gpt-5.5 · ~/x"])
    sent: list = []

    class _Mods:
        class holo_terminal:
            capture = staticmethod(lambda *a, **k: stuck)

        class actions:
            send_to_pane_by_id = staticmethod(lambda *a, **k: sent.append(k) or {"ok": True})

    ok = V._submitted(_Mods, "p1", "tell me a long story, several paragraphs",
                      V.Profile(runtime="codex", boot_s=0, poll_s=0.01, submit_retries=2,
                                submit_timeout_s=0.5, composer_glyph="›"),
                      V._composer_text(baseline, prof))
    assert ok is False, "a prompt still in the composer must NOT be reported as submitted"
    assert sent, "no retry Enter was sent for a swallowed submit"


def test_last_prose_line_skips_chrome_and_returns_real_prose(V):
    """The story-completeness anchor must be PROSE — chrome would make the check vacuous."""
    screen = "\n".join([
        "• …and so the lighthouse keeper finally understood what the sea had been telling him.",
        "› Write tests for @filename",
        "  gpt-5.5 high · ~/agent_observatory_v1/.pane_probe/workspace",
    ])
    assert V._last_prose_line(screen).startswith("…and so the lighthouse keeper")


def test_last_prose_line_ignores_diff_rows_and_spinners(V):
    screen = "\n".join([
        "• Here is the finished implementation of the snake game you asked for today.",
        "   12 +    self.speed = 100  # a numbered diff row is code, never the prose tail",
        "• Working (6s • esc to interrupt)",
    ])
    assert V._last_prose_line(screen).startswith("Here is the finished implementation")


def test_every_series_cli_has_a_profile(V):
    """Cards 2-6 reuse the harness unchanged — each series CLI must already have its row."""
    for cli in ("codex", "opencode", "qwen", "antigravity", "hermes", "grok"):
        assert cli in V.PROFILES, f"no profile row for {cli}"
        assert V.PROFILES[cli].runtime, f"{cli} profile declares no runtime"


def test_codex_leak_table_covers_the_known_background_terminal_candidate(V):
    """The card's named leak candidate must be an explicit, structure-anchored check."""
    import re
    pats = [p for p, _ in V.PROFILES["codex"].chrome_leaks]
    line = "Waited for background terminal · PYTHONPATH=. python3 -m pytest tests/ -q"
    assert any(re.search(p, line) for p in pats), "background-terminal command echo not checked"


def test_codex_leak_table_does_not_eat_real_prose(V):
    """Anti-overreach: real prose that TALKS about these things must not match a leak pattern."""
    import re
    pats = [p for p, _ in V.PROFILES["codex"].chrome_leaks]
    for keep in (
        "I waited for the background terminal to finish, then read the output.",
        "Working through the three failing tests now.",
        "The build shrank the binary (+12 -40) which is a nice win.",
        "I ran the suite and explored the failures before editing anything.",
    ):
        hits = [p for p in pats if re.search(p, keep)]
        assert not hits, f"leak pattern {hits} would eat real prose: {keep!r}"


def test_leak_table_catches_the_box_rule_divider(V):
    """The harness reported PASS on a chat entry ending in `─ Worked for 1m 14s ───…` (auditor
    finding, rework #1): every pattern in the table was start-anchored, and this divider centres
    its label inside the rule. The generic box-rule pattern is what closes that hole — and it is
    in _COMMON_LEAKS, so cards 2-6 inherit the check."""
    import re
    pats = [p for p, _ in V._COMMON_LEAKS]
    for divider in ("─ Worked for 1m 14s ──────────────────────",
                    "──────────── Context left: 42% ──────────",
                    "━━━━━━━━━━ done ━━━━━━━━━━"):
        assert any(re.search(p, divider) for p in pats), f"leak table misses {divider!r}"


def test_leak_table_box_rule_does_not_eat_em_dash_prose(V):
    import re
    pats = [p for p, _ in V.PROFILES["codex"].chrome_leaks]
    keep = "The refactor — a big one — cut the binary by half; I kept the API unchanged."
    assert not [p for p in pats if re.search(p, keep)]


def test_leak_table_catches_the_repaint_mangled_status_frame(V):
    """Auditor finding (rework #2): the table reported PASS on `Working  37s • esc to inte rupt)`.

    Every spinner pattern it had was phrase-based, and a repaint can split or drop characters in
    that phrase. The shape-matched pattern is the same one the parser now drops on, so the check
    and the fix agree by construction instead of sharing a blind spot.
    """
    import re
    pats = [p for p, _ in V.PROFILES["codex"].chrome_leaks]
    for frame in ("Working  37s • esc to inte rupt)",
                  "Working  2m 05s • esc t interrupt)",
                  "Starting MCP servers (1/2): codex_apps (0s • esc to inte rupt)"):
        assert any(re.search(p, frame) for p in pats), f"leak table misses {frame!r}"


def test_leak_table_status_shape_does_not_flag_prose(V):
    import re
    pats = [p for p, _ in V.PROFILES["codex"].chrome_leaks]
    for keep in ("Working 9 21 items still remain in the queue.",
                 "Working on the migration took 20s.",
                 "Starting the server and then explaining how it works."):
        assert not [p for p in pats if re.search(p, keep)], f"table would flag prose: {keep!r}"


def _echo_entries(V, entries, targets):
    """Run the harness's tool-echo rule over hand-built entries (mirrors _evaluate's logic)."""
    out = []
    for b in entries:
        rows = [ln.strip() for ln in b.splitlines() if ln.strip()]
        if not rows:
            continue
        hits = sum(1 for ln in rows if "".join(ln.split()) in targets)
        if hits and hits == len(rows):
            out.append(b)
    return out


_TARGETS = {"python3-mpy_compilesnake.py",
            "printf'q'|timeout5script-qec'TERM=xtermpython3snake.py'/dev/null"}


def test_tool_echo_rule_keeps_a_summary_that_quotes_its_own_commands(V):
    """Live entry (rework #2 run): half prose, half quoted commands — REAL narration.

    A majority threshold flagged this, which is precisely the over-reach the card forbids: the
    model quoting the commands it ran is prose the operator wants to read.
    """
    real = ("Created snake.py:1: a small terminal curses Snake game with arrow/WASD controls, "
            "q to quit, and r to restart after game over.\n"
            "\nVerified with:\n"
            "python3 -m py_compile snake.py\n"
            "printf 'q' | timeout 5 script -qec 'TERM=xterm python3 snake.py' /dev/null")
    assert _echo_entries(V, [real], _TARGETS) == [], "real summary prose flagged as a tool echo"


def test_tool_echo_rule_still_catches_a_pure_command_block(V):
    """A leaked tool block has no prose in it at all — that is what the rule fires on."""
    leak = ("python3 -m py_compile snake.py\n"
            "printf 'q' | timeout 5 script -qec 'TERM=xterm python3 snake.py' /dev/null")
    assert _echo_entries(V, [leak], _TARGETS) == [leak], "a pure tool-command block slipped through"


# ─────────────────────────────────────────────────────────────────────────────
# opencode (live run 2026-07-19_0008). Its composer is the ``┃`` BOX pinned to the bottom of the
# screen, and — unlike codex — its status FOOTER is rendered INSIDE that box, BELOW the typed
# line. Both facts broke the shared submitted-check, silently.
# ─────────────────────────────────────────────────────────────────────────────
_OC_BOX_EMPTY = [
    "  ┃",
    "  ┃",
    "  ┃",
    "  ┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking",
    "  ╹" + "▀" * 60,
    "   /home/user/agent_observatory_v1/.pane_probe/opencode_x/workspace",
]


def _oc_screen(box_rows):
    """A full opencode screen: a conversation turn, a reply, then the composer box."""
    return "\n".join([
        "  ┃",
        "  ┃  an earlier submitted turn",
        "  ┃",
        "",
        "     A reply to it.",
        "",
        "     ▣  Build · MiniMax-M3 · 2.6s",
    ] + [""] * 3 + box_rows)


def test_opencode_composer_is_the_box_not_the_footer_below_it(V):
    """``composer_span="block"`` keeps the input BOX; "tail" would return the footer alone.

    opencode's last ``┃`` line is the status footer, so the codex rule ("that line and everything
    below") hands back the footer + the progress rule + the cwd — and NOTHING the user typed. The
    submitted-check would then report every prompt as submitted the instant it was typed.
    """
    prof = V.PROFILES["opencode"]
    typed = list(_OC_BOX_EMPTY)
    typed[1] = "  ┃  hi"
    composer = V._composer_text(_oc_screen(typed), prof)
    assert "hi" in composer, "the typed prompt must be inside the composer region"


def test_opencode_composer_returns_to_baseline_once_submitted(V):
    """Empty box before typing == empty box after submitting — the short-prompt submit signal.

    Requires ``composer_chrome`` to drop the in-box status footer: it carries a per-poll cost chip
    and flips to `· thinking`, so without stripping it the composer text never equals its baseline.
    """
    prof = V.PROFILES["opencode"]
    baseline = V._composer_text(_oc_screen(_OC_BOX_EMPTY), prof)
    busy = list(_OC_BOX_EMPTY)
    busy[3] = "  ┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking   9.6K (2%) · $0.00"
    assert V._composer_text(_oc_screen(busy), prof) == baseline

    typed = list(_OC_BOX_EMPTY)
    typed[1] = "  ┃  hi"
    assert V._composer_text(_oc_screen(typed), prof) != baseline


def test_opencode_short_prompt_tail_test_is_not_swallowed_by_the_footer(V):
    """The live defect: `hi` is a substring of "t-hi-nking" in the footer.

    With the footer inside the composer region, ``tail not in composer`` could never become true
    and the harness reported the `hi` probe UNSUBMITTED while the pane had already answered.
    """
    prof = V.PROFILES["opencode"]
    submitted = V._composer_text(_oc_screen(_OC_BOX_EMPTY), prof)
    assert "hi" not in submitted, "the mutating footer must not be part of the composer"


def test_last_prose_line_skips_the_merged_frame_and_cwd_row(V):
    """A wide terminal merges the box edge and the far-right cwd column onto ONE row.

    `┃<250 spaces>/home/…/workspace` is 293 chars of mostly-path, so it cleared every length,
    phrase and glyph-only test and became the "final screen line" the story had to contain —
    failing a story that was in fact complete.
    """
    screen = "\n".join([
        "     Mara thanked him politely and went to sit by the window of her apartment.",
        "",
        "     ▣  Build · MiniMax-M3 · 18.7s",
        "  ┃" + " " * 250 + "/home/user/agent_observatory_v1/.pane_probe/opencode_x/workspace",
        "  ╹" + "▀" * 120,
    ])
    assert V._last_prose_line(screen).startswith("Mara thanked him politely")


def test_opencode_done_marker_distinguishes_a_finished_turn_from_the_footer(V):
    """The completion chip carries an ELAPSED TIME; the look-alike status footer does not.

    That duration is what makes "a marker not present when the step started" a usable gate — and
    it must be a SET difference, not a count: an older chip scrolls off as a new one appears, so
    the count can stay flat across a turn that did finish.
    """
    import re
    rx = re.compile(V.PROFILES["opencode"].done_marker)
    assert rx.findall("     ▣  Build · MiniMax-M3 · 18.7s") == ["18.7s"]
    assert rx.findall("  ┃  Build · MiniMax-M3 MiniMax (minimax.io) · thinking") == []
    before, after = {"2.6s", "12.8s"}, {"12.8s", "18.7s"}
    assert after - before == {"18.7s"}
    assert len(after) == len(before), "count is flat across a finished turn — set difference wins"


def test_last_prose_line_cuts_the_interleaved_right_status_column(V):
    """A wide terminal paints the status sidebar on the SAME rows as the conversation.

    opencode wraps its cwd across three rows with the sidebar interleaved, so a row reads
    `…/.pane_probe/<36 spaces>commands` — wordy and long enough to clear every other test.
    The harness must cut at the big interior gap exactly as the parser's
    ``_strip_right_sidebar`` does, or the two disagree about what is even on the row.
    """
    screen = "\n".join([
        "     The keeper went down to the water, and the lamp always glanced back.",
        "   /home/user/agent_observatory_v1/.train-worktrees/11.6K (1%) · $ ctrl+p",
        "   2026-07-19_0008/.pane_probe/" + " " * 36 + "commands",
        "   opencode_20260719_123531/workspace",
    ])
    assert V._last_prose_line(screen).startswith("The keeper went down to the water")


@pytest.mark.parametrize("footer", [
    # run 1 (12:22:47) — the clean cwd footer: no interior space at all.
    "   /home/user/agent_observatory_v1/.train-worktrees/2026-07-19_0008/"
    ".pane_probe/opencode_20260719_122247/workspace",
    # run 3 (12:39:38) — the SAME footer, REPAINT-MANGLED: pyte dropped the `r` of "terminal"
    # and left a space in its place. This is why the anchor cannot be a text-shape rule: the
    # first version of this fix rejected the row for having "no interior space", and one run
    # later the identical row had one. Same lesson as codex's mangled `esc to inte rupt`.
    "   /home/user/agent_te minal_suite/.train-worktrees/2026-07-19_0008/"
    ".pane_probe/opencode_20260719_123938/workspace",
])
def test_last_prose_line_rejects_the_cwd_footer_however_it_repaints(V, footer):
    """The story anchor must read like a SENTENCE, counted in words, not matched by shape.

    Mangling adds a space or two; it does not turn a path into prose. A path yields ~0 purely
    alphabetic tokens however it repaints, while a 40+ char line of real prose yields several.
    """
    screen = "\n".join([
        "     She noted it in her own journal, in a hand considerably less steady.",
        footer,
    ])
    assert V._last_prose_line(screen).startswith("She noted it in her own journal")


def test_last_prose_line_still_returns_a_real_reply_tail(V):
    """Anti-overreach: the four skip rules must not eat an ordinary final prose line."""
    screen = "\n".join([
        "     An earlier paragraph of the story that we do not want.",
        "",
        "     Mara thanked him politely and hung up the phone and went to sit by the window.",
    ])
    assert V._last_prose_line(screen).startswith("Mara thanked him politely")


def test_code_body_crosscheck_is_not_vacuous_for_a_numbered_echo(V):
    """The cross-stream check must count how the CLI actually RENDERS a write.

    Two independent bugs made this check pass on a chat visibly full of code, through four live
    runs: it counted only `+`/`-` diff rows (opencode echoes NUMBERED lines and emits no diff
    rows at all, so it always "checked 0 diff lines"), and it compared whole line to whole line
    (opencode's parser space-joins a turn, so a leaked block arrives as ONE long chat line).
    """
    code = "\n".join(["1 import pygame", "2 import random",
                      "7 W, H = COLS * CELL, ROWS * CELL", "10 BLACK = (0, 0, 0)"])
    leaked = "1 import pygame 2 import random 3 import sys 4 5 CELL = 20 " \
             "7 W, H = COLS * CELL, ROWS * CELL 10 BLACK = (0, 0, 0)"
    streams = {"chat": [("assistant", leaked)], "code": code, "tools": [],
               "files": {"chat": [], "code": [], "tools": []}}
    steps = [{"step": "code", "sent": True, "submitted": True, "completed": True}]
    caps = [V.Capture("story", 0.0, "     A closing line of prose that is quite long indeed.")]
    f = V._evaluate(V.PROFILES["opencode"], V.TRAFFIC["conversational"], streams, caps, steps)
    by_name = {n: (ok, detail) for n, ok, detail in f.checks}
    ok, detail = by_name["chat holds ZERO code bodies that code_history captured"]
    assert not ok, f"leaked code body went unnoticed: {detail}"


def test_code_body_crosscheck_does_not_fire_on_clean_prose(V):
    """Anti-overreach: the >25-char floor keeps the substring test off ordinary narration."""
    streams = {"chat": [("assistant", "I created snake.py with pygame; run it with python snake.py.")],
               "code": "\n".join(["1 import pygame", "7 W, H = COLS * CELL, ROWS * CELL"]),
               "tools": [], "files": {"chat": [], "code": [], "tools": []}}
    steps = [{"step": "code", "sent": True, "submitted": True, "completed": True}]
    caps = [V.Capture("story", 0.0, "     A closing line of prose that is quite long indeed.")]
    f = V._evaluate(V.PROFILES["opencode"], V.TRAFFIC["conversational"], streams, caps, steps)
    by_name = {n: (ok, detail) for n, ok, detail in f.checks}
    assert by_name["chat holds ZERO code bodies that code_history captured"][0]


def _grok_duplication_result(V, assistant):
    streams = {"chat": [("assistant", body) for body in assistant],
               "code": "Write snake.py\n1 import curses\n2 class SnakeGame:",
               "tools": [{"tool": "Write", "target": "snake.py", "status": ""}],
               "files": {"chat": [], "code": [], "tools": []}}
    steps = [
        {"step": key, "sent": True, "submitted": True, "completed": True}
        for key in ("chat", "code", "story")
    ]
    caps = [V.Capture("story", 0.0, "The final complete sentence closes the story cleanly.")]
    findings = V._evaluate(V.PROFILES["grok"], V.TRAFFIC["conversational"], streams, caps, steps)
    return {name: (ok, detail) for name, ok, detail in findings.checks}[
        "repeated captures produce ONE chat entry (no duplicates)"]


def test_grok_gate_rejects_growing_prefix_entries(V):
    short = "In the last gray hour before dawn, the village woke."
    full = short + " The final complete sentence closes the story cleanly."
    ok, detail = _grok_duplication_result(V, ["Hi there.", "Created snake.py.", short, full])
    assert not ok
    assert "prefixes=1" in detail and "4 entries for 3 completed probes" in detail


def test_grok_gate_requires_exactly_one_entry_per_completed_probe(V):
    ok, detail = _grok_duplication_result(
        V,
        ["Hi there.", "Created snake.py.",
         "The final complete sentence closes the story cleanly."],
    )
    assert ok, detail


def test_grok_leak_table_catches_embedded_repaint_box_glyph(V):
    import re
    patterns = [pattern for pattern, _ in V.PROFILES["grok"].chrome_leaks]
    leak = "In the last gray hour─before─dawn, the fishing┤village woke."
    assert any(re.search(pattern, leak) for pattern in patterns)
    keep = "The last gray hour — before dawn — passed quietly."
    assert not any(re.search(pattern, keep) for pattern in patterns)


def test_last_prose_line_skips_claudes_pre_filled_composer(V):
    """Claude frames its composer with horizontal RULES and pre-fills it with a SUGGESTED
    follow-up. That suggestion is clean, sentence-shaped prose 50 characters long, so it cleared
    every chrome test in `_last_prose_line` and became the "reply tail" the completeness check
    demanded be present in chat — i.e. the check demanded that never-sent text be STORED, and
    failed a coder run whose reply had in fact been captured complete (live, 2026-07-20).

    A rule-delimited prompt row is the input box; a submitted turn sits bare in the transcript.
    """
    screen = "\n".join([
        "● I read it back, and the edit you asked for is already done, so I made no changes here.",
        "  I kept each docstring to a single imperative line per PEP 257 rather than adding blocks.",
        "✻ Cooked for 12s",
        "─" * 80,
        "❯ add type hints and Args/Returns to each docstring",
        "─" * 80,
        "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← 4 agents",
    ])
    tail = V._last_prose_line(screen)
    assert "add type hints" not in tail, "the composer was returned as the reply tail"
    assert tail.startswith("I kept each docstring")


def test_last_prose_line_still_returns_a_bare_submitted_turn_context(V):
    """The composer skip needs a rule on BOTH sides — a reply tail that merely follows a divider
    must still be found, or the completeness check goes vacuous."""
    screen = "\n".join([
        "─" * 80,
        "● The keeper went down to the water and counted the boats one final time that evening.",
    ])
    assert V._last_prose_line(screen).startswith("The keeper went down to the water")


# ── qwen's mid-turn confirmation dialog ──────────────────────────────────────────────────────
# Verbatim from the live run 3 code probe (pane 4fe6d5d6a202, 2026-07-20): qwen/MiniMax-M3 raised
# a plan-approval menu UNDER --yolo and sat on it. The turn was neither working nor finished, so
# the step would have burned its full 600s timeout and left code_history/tool_calls empty for a
# turn that never got to write anything.
_QWEN_CONFIRM = "\n".join([
    "     - Keep everything self-contained in snake.py",
    "   ?  AskUserQuestion Ask user 1 question ←",
    "",
    "   Game plan",
    "",
    "   Should I proceed with this Snake game plan?",
    "",
    "   ❯ 1. Build it (Recommended)",
    "        Create the single-file tkinter game exactly as outlined.",
    "     2. Adjust plan",
    "     3. Type something...",
    "",
    "   ↑/↓: Navigate | Enter: Select | Esc: Cancel",
    "",
    "  ⠏ Waiting for user confirmation...",
])


def test_qwen_confirm_pattern_matches_the_live_parked_dialog(V):
    import re
    rx = re.compile(V.PROFILES["qwen"].confirm_pattern)
    assert rx.search(_QWEN_CONFIRM), "the live plan-approval dialog must be recognised"


def test_qwen_confirm_pattern_does_not_fire_on_an_ordinary_working_screen(V):
    import re
    rx = re.compile(V.PROFILES["qwen"].confirm_pattern)
    ordinary = "\n".join([
        "  ✦ Created snake.py. It compiles cleanly.",
        "   ✓  WriteFile Writing to snake.py",
        "  ⠴ The truth is in here... somewhere... (2s · ↑ 41 tokens · esc to cancel)",
        "*   Type your message or @path/to/file",
        "  YOLO mode (shift + tab to cycle)",
    ])
    assert not rx.search(ordinary), "a normal working/idle screen is not a confirmation dialog"


def test_confirm_pattern_is_anchored_on_dialog_chrome_not_model_prose(V):
    """The question text is model-authored and changes every turn; the key-hint bar and the
    spinner caption are the dialog's OWN chrome. Anchoring on the prose would make the knob a
    vocabulary list that the next question silently defeats."""
    import re
    rx = re.compile(V.PROFILES["qwen"].confirm_pattern)
    # Same dialog, completely different question — must still be recognised.
    other = "\n".join([
        "   Should I refactor the parser first?",
        "   ↑/↓: Navigate | Enter: Select | Esc: Cancel",
    ])
    assert rx.search(other)
    # The question ALONE, with no dialog chrome, is just prose and must not match.
    assert not rx.search("   Should I proceed with this Snake game plan?")


def test_only_qwen_declares_a_confirm_pattern_by_default(V):
    """The knob defaults off: a CLI that never parks must not get stray Enters mid-turn."""
    assert V.PROFILES["codex"].confirm_pattern == ""
    assert V.PROFILES["claude"].confirm_pattern == ""


# ── the two USER-side / tool-row gates (rework #2) ────────────────────────────────────────────
# Both were added because the acceptance harness reported VALIDATED on a chat_history that held a
# raw tool-panel row AND a user turn nobody typed: every other leak check reads only ASSISTANT
# entries, and the chrome table is a vocabulary that simply had no entry for qwen's blocked-on-user
# row. These lock the checks themselves, so the gate cannot silently lose its teeth again.

def _run_checks(V, chat, steps=None, tools=None):
    """Run _evaluate over a minimal stream set and return {check name: (passed, detail)}."""
    traffic = V.TRAFFIC["conversational"]
    steps = steps or [{"step": s.key, "sent": True, "submitted": True, "completed": True}
                      for s in traffic.steps]
    streams = {"chat": chat, "code": "", "tools": tools or [],
               "files": {"chat": [], "code": [], "tools": []}}
    findings = V._evaluate(V.PROFILES["qwen"], traffic, streams, [], steps)
    return {name: (passed, detail) for name, passed, detail in findings.checks}


_SENT = [(s_key, txt) for s_key, txt in (
    ("chat", "hi"),
    ("code", "make a small snake game in snake.py"),
    ("story", "tell me a long story, several paragraphs"),
)]


def test_fabricated_user_turn_is_caught(V):
    """The live leak: an AskUserQuestion option row archived as something the user said."""
    chat = [("user", txt) for _, txt in _SENT]
    chat.append(("user", "1. Tkinter desktop (Recommended)"))
    chat.append(("assistant", "a real reply"))
    passed, detail = _run_checks(V, chat)["chat holds ZERO user turns the probe never typed"]
    assert not passed
    assert "Tkinter desktop" in detail


def test_user_turns_the_probe_typed_are_accepted(V):
    chat = [("user", txt) for _, txt in _SENT] + [("assistant", "a real reply")]
    passed, _ = _run_checks(V, chat)["chat holds ZERO user turns the probe never typed"]
    assert passed


def test_width_truncated_user_turn_is_not_called_fabricated(V):
    """A long prompt can be width-truncated on the screen the parser read. That is a rendering
    artifact of a REAL turn, so a strict prefix of a sent prompt must not be flagged."""
    chat = [("user", "tell me a long story, several par"), ("assistant", "a real reply")]
    passed, _ = _run_checks(V, chat)["chat holds ZERO user turns the probe never typed"]
    assert passed


def test_raw_tool_panel_row_in_a_chat_body_is_caught(V):
    """Verbatim from live run 5 — the row the chrome vocabulary had no entry for."""
    chat = [("user", "hi"),
            ("assistant", "Plan\n?  AskUserQuestion Ask user 1 question ←\nGame style")]
    passed, detail = _run_checks(V, chat)["chat holds ZERO raw tool-panel rows"]
    assert not passed
    assert "AskUserQuestion" in detail


def test_tool_row_gate_does_not_eat_prose_that_uses_a_glyph(V):
    """The tool COLUMN's padding is the discriminator, not the glyph: a model writing "✓ Done" in
    its own prose uses one space, the renderer uses the column. Without that the gate would flag
    ordinary checklist prose on every CLI in the series."""
    chat = [("user", "hi"),
            ("assistant", "Here is the status:\n✓ Done\n✓ Tests pass\n? Are you sure about that")]
    passed, detail = _run_checks(V, chat)["chat holds ZERO raw tool-panel rows"]
    assert passed, detail
