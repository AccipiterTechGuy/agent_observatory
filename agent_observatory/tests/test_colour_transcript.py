"""Locks the colour path: classify a capture by what the TERMINAL drew, not by text shape.

Three properties carry this work, and each is a way it could ship broken and look fine:

  * it must be THEME-INDEPENDENT — a rule keyed on one operator's RGB values breaks silently under
    another theme, which is worse than the shape rules it replaces;
  * it must FALL BACK — colour is absent under NO_COLOR, in a pipe, on a dumb terminal and in every
    stripped capture already on disk, and classifying those as all-prose would be a bigger leak
    than any this fixes;
  * it must be ADDITIVE — the capture path is shared by all ten runtimes, so no existing caller may
    receive anything different because this exists.

The real-capture tests use raw ANSI recorded from LIVE panes (`tests/fixtures/raw/`), because the
whole claim is about attributes and every other fixture in this repo is already stripped of them.
"""
import json
from pathlib import Path

import pytest

pyte = pytest.importorskip("pyte")

from observatory import claude_transcript  # noqa: E402
from observatory import colour_transcript as ct  # noqa: E402
from observatory import opencode_screen  # noqa: E402

RAW = Path(__file__).resolve().parent / "fixtures" / "raw"


def _area_py_files(*areas):
    """Every .py under the named hot-path areas — the never-wired scans' real list."""
    root = Path(__file__).resolve().parent.parent
    return sorted(p for area in areas for p in (root / area).rglob("*.py"))


def _ptyd_py_files():
    """The ptyd package tree — scanned for the same never-wired contract."""
    ptyd = Path(__file__).resolve().parent.parent.parent / "pty_terminal"
    return sorted(ptyd.rglob("*.py")) if ptyd.is_dir() else []


def _load_raw(stem: str):
    """A live-recorded raw capture, rendered with its own geometry.

    ``newline=""`` is load-bearing: a raw capture positions text with CARRIAGE RETURNS and Python's
    universal-newline translation turns each one into a line feed — the fixture then renders as
    shredded text, one row interleaved with the row it was meant to overwrite. Found the hard way.
    """
    geom = json.loads((RAW / f"{stem}.geom.json").read_text(encoding="utf-8"))
    with open(RAW / f"{stem}.ansi", encoding="utf-8", newline="") as fh:
        return ct.render(fh.read(), geom["cols"], geom["rows"])


def _load_grid(stem: str):
    """A live capture stored as its RENDERED grid — the same measurement, without a 400 KB ring."""
    d = json.loads((RAW / f"{stem}.grid.json").read_text(encoding="utf-8"))
    pane = ct.PaneRender(cols=d["cols"], rows=d["rows"])
    pane.lines = [[ct.CellRun(fg=fg, bg=bg, text=text) for fg, bg, text in line]
                  for line in d["lines"]]
    return pane


def _kinds_for(pane, **kw):
    return dict(zip(pane.text_lines(), ct.kinds(pane, **kw)))


# ── the synthetic transcript, painted in two unrelated themes ────────────────
# Same conversation, same layout, different palettes AND different colour encodings (24-bit vs the
# 256-colour cube). If any rule below were keyed on a value rather than a relation, these two would
# not classify the same way — which is exactly how a value-keyed rule fails: silently, on someone
# else's machine.

DARK = {"fg": "\x1b[38;2;248;248;242m", "kw": "\x1b[38;2;249;38;114m",
        "str": "\x1b[38;2;230;219;116m", "num": "\x1b[38;2;190;132;255m",
        "bubble": "\x1b[48;2;55;55;55m", "add": "\x1b[48;2;0;27;41m",
        "add2": "\x1b[48;2;0;48;71m", "badge_fg": "\x1b[38;2;0;0;0m",
        "badge_bg": "\x1b[48;2;102;204;204m", "dim": "\x1b[38;2;153;153;153m"}
LIGHT = {"fg": "\x1b[38;5;235m", "kw": "\x1b[38;5;25m", "str": "\x1b[38;5;28m",
         "num": "\x1b[38;5;91m", "bubble": "\x1b[48;5;254m", "add": "\x1b[48;5;194m",
         "add2": "\x1b[48;5;157m", "badge_fg": "\x1b[38;5;255m",
         "badge_bg": "\x1b[48;5;24m", "dim": "\x1b[38;5;245m"}
RESET = "\x1b[0m"
COLS = 60


def _transcript(t):
    """One screen: a typed message, prose, a code block, a diff pair, a badge — in theme ``t``."""
    def pad(s, bg):
        return bg + s + " " * max(0, COLS - len(s)) + RESET

    rows = [
        pad("❯ please rename the flag", t["bubble"]),
        pad("  and update its tests", t["bubble"]),
        "",
        "I renamed it and updated the tests.",
        "",
        f'  12 {t["kw"]}def{RESET} {t["fg"]}rename{RESET}({t["num"]}1{RESET}):',
        f'  13     {t["str"]}"ok"{RESET}',
        t["add"] + f'  14 + {t["kw"]}def{RESET}{t["add"]} {t["fg"]}rename{RESET}{t["add"]} '
                   f'{t["add2"]}flag{RESET}{t["add"]}:' + " " * 20 + RESET,
        t["dim"] + "─" * 20 + RESET + t["badge_fg"] + t["badge_bg"] + " status " + RESET,
    ]
    return "\r\n".join(rows) + "\r\n"


def _render_theme(t):
    return ct.render(_transcript(t), COLS, len(_transcript(t).split("\r\n")) + 2)


def test_the_same_transcript_classifies_the_same_under_two_unrelated_themes():
    """THE acceptance criterion. Dark truecolour vs a light 256-colour palette: not one value in
    common, and the encodings differ too. If this fails, the design is keyed on values and must be
    reworked — that is written into the card, and this is the test that would say so."""
    dark = ct.kinds(_render_theme(DARK))
    light = ct.kinds(_render_theme(LIGHT))
    assert dark == light
    assert ct.MESSAGE in dark and ct.CODE in dark and ct.DIFF in dark and ct.PROSE in dark


def test_the_four_classes_come_out_right_on_the_painted_transcript():
    """user / prose / code / diff, from attributes alone."""
    pane = _render_theme(DARK)
    got = _kinds_for(pane)
    assert got["❯ please rename the flag"] == ct.MESSAGE
    assert got["  and update its tests"] == ct.MESSAGE
    assert got["I renamed it and updated the tests."] == ct.PROSE
    assert got["  12 def rename(1):"] == ct.CODE
    assert got["  14 + def rename flag:"] == ct.DIFF


def _multiline_msg_between(above, below, t):
    """A two-row user bubble with ``above`` before it and ``below`` after it, in theme ``t``.

    ``above``/``below`` are ("diff"|"prose"). Anchors the baseline with real default-bg prose up
    top so the bubble is measured against ``default``/``default`` exactly as on a live screen.
    """
    def pad(s):
        return t["bubble"] + s + " " * max(0, COLS - len(s)) + RESET

    def diff():
        return (t["add"] + f'{t["num"]} 14{RESET}{t["add"]} + {t["kw"]}def{RESET}{t["add"]}'
                f'{t["fg"]} f():' + " " * 20 + RESET)
    edge = {"diff": diff, "prose": lambda: "● I'll do that now."}
    rows = ["Ordinary reply prose anchoring the baseline as default/default.",
            "A second line of plain default-foreground prose text.", "",
            edge[above](), pad("❯ please also rename"), pad("  the second flag too"),
            edge[below]()]
    return ct.render("\r\n".join(rows) + "\r\n", COLS, len(rows) + 2)


def test_a_multiline_user_message_is_demoted_to_diff_only_when_code_is_on_BOTH_sides():
    """The run-promotion the sibling card added (`_link_blocks`) is what stops claude's compact diff
    from leaking a bare line-number row as a typed turn — but it must never eat a REAL user message.
    Its guard is the relation, not a value: a message run becomes DIFF only when bounded by code/diff
    on BOTH ends, because a real bubble is separated from the code around it by the assistant's `●`
    reply below and prose/blanks above. So a two-row bubble with a diff above but the assistant's
    prose reply below (the LIVE layout — a reply always opens with a `●` prose row) stays a MESSAGE;
    only the degenerate diff-both-sides case, which a real turn boundary never produces, is demoted.
    Proven in two unrelated themes so the boundary is a relation, not this machine's palette."""
    for t in (DARK, LIGHT):
        got = _kinds_for(_multiline_msg_between("diff", "prose", t))
        assert got["❯ please also rename"] == ct.MESSAGE
        assert got["  the second flag too"] == ct.MESSAGE      # the wrapped row, no glyph
        # and the same bubble with a `●` prose row REPLACED by code on both sides is the only demote
        got2 = _kinds_for(_multiline_msg_between("diff", "diff", t))
        assert got2["❯ please also rename"] == ct.DIFF
        assert got2["  the second flag too"] == ct.DIFF


def test_a_badge_is_not_a_message_because_its_background_stops_with_its_text():
    """The relation that separates "a block someone typed" from "a badge the CLI drew" — measured
    live: claude pads a user message's background to the full pane width (a 71-char message carried
    49 further cells of it) while the status banner's background ends with its word."""
    pane = _render_theme(DARK)
    got = _kinds_for(pane)
    badge = next(text for text in got if "status" in text)
    assert got[badge] == ct.CHROME


# ── the fallback ─────────────────────────────────────────────────────────────

def test_an_uncoloured_capture_reports_no_colour_rather_than_all_prose():
    """NO_COLOR, a pipe, a dumb terminal, every stripped capture on disk. `classify` returns None —
    not a confident-looking list of "prose" — so the caller must decide to fall back."""
    plain = "❯ please rename the flag\r\nI renamed it.\r\n  12 def rename(1):\r\n"
    pane = ct.render(plain, COLS, 6)
    assert ct.has_attributes(pane) is False
    assert ct.classify(pane) is None
    assert ct.kinds(pane) is None


def test_the_parser_without_colours_is_byte_for_byte_what_it_was():
    """ADDITIVE, proven rather than intended: the sweep, /api/session_log and every existing test
    call `parse(lines)` with no colours, and must receive exactly what they received before. The
    shared capture path is the file class that already caused one regression this series."""
    lines = ["❯ hello there", "● hi back", "  622 +def f():", "  623 +    return 1"]
    assert claude_transcript.parse(lines) == claude_transcript.parse(lines, colours=None)
    assert claude_transcript.parse(lines, colours=[]) == claude_transcript.parse(lines)
    assert opencode_screen.parse(["  ┃  hello"]) == opencode_screen.parse(["  ┃  hello"],
                                                                         colours=None)


def test_a_partial_colour_list_keeps_the_shape_rule_for_the_rows_it_misses():
    """A capture and its render can disagree by a row after a mid-repaint fetch. That must cost one
    row's colour, not the parse — and the rows with no kind still get the shape rule."""
    lines = ["❯ hello", "  622 +def f():", "  623 +    return 1"]
    out = claude_transcript.parse(lines, colours=[ct.MESSAGE])
    assert "❯ user" in out
    assert not any("def f()" in line and not line.startswith("[code") for line in out)


def test_colour_replaces_the_code_shape_rule_rather_than_joining_it(monkeypatch):
    """The acceptance criterion "with NO shape heuristic consulted" — for the rule it is ABOUT.

    Scope, stated precisely after audit rework #1 flagged the original claim as too broad: on a
    fully-coloured claude capture the line-number-and-spacing rule (`code_screen_flags`, four passes
    and still missing fused rows) is not consulted — not called. The anti-over-reach guards
    (`choice_menu_flags`, `composer_flags`, `gutter_splice_flags`) DO still run, deliberately: they
    say what a row is NOT, colour is the stronger signal for what a row IS, and letting colour
    outrank them re-opened a closed leak class (see `test_a_padded_dialog_row_is_still_not_a_typed_turn`).
    """
    def boom(_lines):
        raise AssertionError("the shape rule was consulted on a fully-coloured capture")

    monkeypatch.setattr(claude_transcript, "code_screen_flags", boom)
    lines = ["❯ hello there", "  622 +def f():", "  623 +    return 1", "done"]
    out = claude_transcript.parse(lines, colours=[ct.MESSAGE, ct.DIFF, ct.DIFF, ct.PROSE])
    assert "❯ user" in out and "hello there" in out
    assert not any(line == "  622 +def f():" for line in out)


# ── real captures, live-recorded ─────────────────────────────────────────────

def test_real_claude_capture_finds_the_typed_message_and_its_wrapped_rows():
    """A live claude pane (ring prefix). The message is five rows long and only its FIRST carries
    the `❯` glyph — the wrapped rows are recoverable from the background alone, which is what the
    glyph rule cannot do when a repaint clips the glyph column."""
    pane = _load_raw("claude_live_user_and_prose")
    rows = ct.classify(pane)
    msg = [r.text.strip() for r in rows if r.kind == ct.MESSAGE]
    assert any("You have joined coding session" in t for t in msg)
    assert any("prompt is coming." in t for t in msg)          # the LAST wrapped row, no glyph
    prose = [r.text.strip() for r in rows if r.kind == ct.PROSE]
    assert any("I'll start by joining the session" in t for t in prose)


def test_real_claude_capture_reads_a_diff_row_off_its_background():
    """The row that cost three passes to classify from text — `667 +   \"\"\"The vetted CATALOG…` —
    has a diff background ON it. This is that case, recorded live: an edit's `-`/`+` pair comes back
    DIFF, the context rows around it CODE, and the reply above them PROSE."""
    pane = _load_grid("claude_live_code_and_diff")
    rows = ct.classify(pane)
    by_text = {r.text.strip(): r.kind for r in rows}
    diffs = [t for t, k in by_text.items() if k == ct.DIFF]
    assert any(t.startswith("162 -") for t in diffs)
    assert any(t.startswith("162 +") for t in diffs)
    assert by_text["155      ink = [(r, len(r.text.strip())) for r in line if r.text.strip()]"] \
        == ct.CODE
    assert by_text["● Update(observatory/colour_transcript.py)"] == ct.PROSE


def test_a_compact_toolresult_diff_row_is_a_diff_not_a_user_message():
    """The gap a LIVE claude coder pane exposed (this card): claude's tool-result COMPACT diff draws
    just a line number in one accent and the source in one more — ` 147 +` then the code. That is
    TWO foregrounds, exactly a padded user bubble's count, so the raw foreground threshold read every
    such row as a MESSAGE and the parser then archived a whole file-write diff as typed user turns.

    The fix is `block_fgs_big`: count only foregrounds inking MORE than a glyph, excluding the pane's
    own default fg. A diff row's line-number + source pair is then two SUBSTANTIAL non-default
    colours (a diff); a bubble's text + 1-char glyph is one (a message). Recorded live from a claude
    pane's `⎿ Updated …` diff — the rows must classify DIFF, none of them MESSAGE, and the parser
    must emit NO user turn for the block."""
    pane = _load_grid("claude_live_toolresult_diff")
    rows = ct.classify(pane)
    by_text = {r.text.strip(): r.kind for r in rows}
    numbered = {t: k for t, k in by_text.items()
                if t[:5].rstrip("+- ").strip().isdigit()}      # the ` 190 +`/` 193 -` line-number rows
    assert numbered, "the fixture must carry compact diff rows"
    # NONE of them may be a MESSAGE — that is the leak (a diff row archived as a typed user turn).
    assert not any(k == ct.MESSAGE for k in numbered.values()), \
        f"a compact diff row leaked as a MESSAGE: {[t for t, k in numbered.items() if k == ct.MESSAGE]}"
    # and the changed (+/-) rows land as DIFF — the positive proof the fix fired, not just avoided.
    changed = {t: k for t, k in numbered.items() if "+" in t[:6] or "-" in t[:6]}
    assert changed and all(k == ct.DIFF for k in changed.values()), \
        f"a +/- diff row did not classify DIFF: {changed}"
    # the parser must not archive ANY line-number diff row as a turn (the real briefing user turn on
    # this full-screen capture is fine — the point is that no ` 190 +` row joins it).
    out = claude_transcript.parse(pane.text_lines(), colours=rows)
    turn_bodies = [ln for ln in out if ln not in ("❯ user", "● assistant")]
    assert not any(ln.strip()[:5].rstrip("+- ").strip().isdigit() for ln in turn_bodies)


def _numbered_rows(rows):
    """The line-number rows of a compact tool-result diff/write — first token is a digit."""
    out = {}
    for r in rows:
        parts = r.text.strip().split(None, 1)
        if parts and parts[0].isdigit() and len(r.text.strip()) > len(parts[0]):
            out[r.text.strip()] = r.kind
    return out


def test_a_new_file_write_diff_never_reaches_chat_as_a_user_turn():
    """The verification sibling's SECOND live capture: a claude ``● Write(worm.py)`` — a whole
    NEW-FILE write, every row an ADDITION with a bare line number and syntax-highlighted source on
    the pane's own background (a write is not a ``+``/``-`` diff). Its numbered rows are CODE, never
    MESSAGE, and the parser emits no user turn for them. Recorded live (this card) to prove the
    all-additions case the prior card's single ``⎿ Updated`` fixture did not cover — from a FRESH
    pane, not a value re-run of the same recording."""
    pane = _load_grid("claude_live_write_newfile")
    rows = ct.classify(pane)
    numbered = _numbered_rows(rows)
    assert numbered, "the fixture must carry the write's numbered source rows"
    assert not any(k == ct.MESSAGE for k in numbered.values()), \
        f"a new-file write row leaked as a MESSAGE: {[t for t, k in numbered.items() if k == ct.MESSAGE]}"
    assert all(k in (ct.CODE, ct.DIFF) for k in numbered.values()), \
        f"a write's source row is neither code nor diff: {numbered}"
    out = claude_transcript.parse(pane.text_lines(), colours=rows)
    bodies = [ln for ln in out if ln not in ("❯ user", "● assistant")]
    assert not any(ln.strip().split(None, 1)[:1] and ln.strip().split(None, 1)[0].isdigit()
                   and "#!/usr/bin" in ln for ln in bodies)
    assert not any("import curses" in ln and ln.strip()[:1].isdigit() for ln in bodies)


def test_a_real_edit_diff_with_removals_classifies_diff_never_a_user_turn():
    """The verification sibling's THIRD live capture: a claude ``● Update(worm.py)`` compact diff
    carrying BOTH removed (``-``) and added (``+``) line-number rows. Every ``+``/``-`` row lands
    DIFF — the ``block_fgs_big`` fix on fresh real data — the removal rows included (the all-removals
    half the prior fixture did not exercise), none is a MESSAGE, and the parser archives no
    line-number row as a typed turn."""
    pane = _load_grid("claude_live_edit_removals")
    rows = ct.classify(pane)
    numbered = _numbered_rows(rows)
    changed = {t: k for t, k in numbered.items()
               if t.split(None, 1)[1][:1] in "+-"}          # the +/- rows
    removals = {t: k for t, k in changed.items() if t.split(None, 1)[1][:1] == "-"}
    assert removals, "the fixture must carry removal (-) rows"
    assert all(k == ct.DIFF for k in changed.values()), \
        f"a +/- diff row did not classify DIFF: {changed}"
    assert not any(k == ct.MESSAGE for k in numbered.values()), \
        f"a compact diff row leaked as a MESSAGE: {[t for t, k in numbered.items() if k == ct.MESSAGE]}"
    out = claude_transcript.parse(pane.text_lines(), colours=rows)
    turn_bodies = [ln for ln in out if ln not in ("❯ user", "● assistant")]
    assert not any(ln.strip()[:5].rstrip("+- ").strip().isdigit() for ln in turn_bodies)


def test_real_opencode_capture_tells_a_user_message_from_tool_output_in_the_same_gutter():
    """The opencode leak class the card expects this to subsume. Both rows are `┃ <text>`; nothing
    in the text says which is which. The colour does: the user block's gutter glyph is painted in an
    accent, the tool block's in one of the pane's own background colours."""
    pane = _load_raw("opencode_live_probe")
    with open(RAW / "opencode_live_probe.ansi", encoding="utf-8", newline="") as fh:
        raw = fh.read()
    geom = json.loads((RAW / "opencode_live_probe.geom.json").read_text(encoding="utf-8"))
    early = ct.render(raw[:60000], geom["cols"], geom["rows"])     # while the message is on screen
    rows = ct.classify(early, gutter_marker=True)
    msg = [r.text.strip() for r in rows if r.kind == ct.MESSAGE]
    assert any("write hello.py that prints hi" in t for t in msg)
    listing = [r for r in rows if "oc_dialog_probe" in r.text]      # `ls` output in the SAME gutter
    assert listing and all(r.kind != ct.MESSAGE for r in listing)


def test_real_opencode_capture_reads_its_diff_off_the_background_too():
    """Not claude-specific: opencode's own edit renders `1 - print(\"hi\")` / `1 + print(\"bye\")`
    on added/removed backgrounds, and they classify as DIFF with no gutter rule consulted."""
    pane = _load_raw("opencode_live_probe")
    diffs = [r.text.strip() for r in ct.classify(pane, gutter_marker=True) if r.kind == ct.DIFF]
    assert any('- print("hi")' in t for t in diffs)
    assert any('+ print("bye")' in t for t in diffs)


def test_colour_removes_two_real_leaks_from_a_real_opencode_transcript():
    """The end-to-end claim, on a live capture: today's rules archive this pane's `ls` output AND
    its `Click to expand` chrome as things the OPERATOR typed. With the colours supplied both are
    gone and the genuine assistant reply is untouched. This is the regression pin for the whole
    card — if the colour path stops paying for itself, it fails here."""
    pane = _load_raw("opencode_live_probe")
    lines = pane.text_lines()
    rows = ct.classify(pane, gutter_marker=True)
    before = opencode_screen.parse(lines)
    after = opencode_screen.parse(lines, colours=rows)
    assert any("oc_dialog_probe" in line for line in before)        # the leak, today
    assert any("Click to expand" in line for line in before)
    assert not any("oc_dialog_probe" in line for line in after)     # gone, by colour
    assert not any("Click to expand" in line for line in after)
    assert "Done. hello.py now prints bye." in after                # the real reply survives


def test_a_real_claude_capture_parses_the_same_with_and_without_colour():
    """Colour must not COST anything where the shape rules already work. On a live claude capture
    whose turns today's rules get right, supplying the colours changes nothing."""
    pane = _load_raw("claude_live_user_and_prose")
    lines = pane.text_lines()
    assert claude_transcript.parse(lines, colours=ct.classify(pane)) \
        == claude_transcript.parse(lines)


def test_opencode_colour_governs_the_gutter_zone_and_the_indent_zone_stays_shape_driven():
    """The HONEST boundary, written down after audit rework #1 caught the claim overreaching.

    On opencode, colour decides the gutter zone — user message vs tool output, which is that file's
    whole leak class — and nothing else. The indented assistant zone is still 100% shape-driven, and
    it has to be: opencode paints its ENTIRE screen (this pane's baseline is `eeeeee`/`141414`, not
    `default`), and its real reply and its tool status line are drawn identically as far as the
    relations can see. Measured on this fixture:

        '  Done. hello.py now prints bye.'  -> chrome 0.8   (text on the panel background)
        '  + Thought: 110ms'                -> chrome 0.8   (text on the panel background)

    Dropping the indent zone on that signal would delete a genuine reply. So the shape rules there
    are load-bearing, not vestigial, and this test fails if someone "finishes the job" by removing
    them without a signal that actually separates those two rows."""
    pane = _load_raw("opencode_live_probe")
    rows = ct.classify(pane, gutter_marker=True)
    by_text = {r.text.strip(): r for r in rows}
    assert by_text["Done. hello.py now prints bye."].kind == ct.CHROME
    assert by_text["+ Thought: 110ms"].kind == ct.CHROME
    # ... and the parser recovers the reply anyway, because the indent zone's shape rules ran.
    assert "Done. hello.py now prints bye." in opencode_screen.parse(pane.text_lines(),
                                                                     colours=rows)


# ── anti-over-reach: colour may not outrank the guards ───────────────────────

def test_a_padded_dialog_row_is_still_not_a_typed_turn():
    """Audit rework #1. The colour `message` branch used to sit at the TOP of the parse loop, ahead
    of the composer / choice-menu / splice guards — so a choice-dialog row whose selection highlight
    happened to be padded across the pane was promoted to a typed user turn by its colour alone,
    re-opening the leak class `test_choice_dialog_options_are_never_archived_as_a_user_turn` had
    closed. The guards are cheap and pinned by their own real-capture fixtures, and colour is a
    stronger signal for what a row IS than for what it is NOT — so they run first now.

    This is the auditor's repro, kept verbatim as the regression pin."""
    bg = "\x1b[48;2;55;55;55m"
    selected = "❯ 1. Yes, switch to Sonnet 5"
    rows = ["Do you want to switch model?", "",
            bg + selected + " " * (COLS - len(selected)) + RESET,   # padded to EXACTLY the width:
            "  2. No, go back", "", "● ok"]                         # one over and the row wraps
    pane = ct.render("\r\n".join(rows) + "\r\n", COLS, len(rows) + 2)
    colours = ct.classify(pane)
    assert any(r.kind == ct.MESSAGE for r in colours)          # colour DOES call it a message …
    out = claude_transcript.parse(pane.text_lines(), colours=colours)
    assert "❯ user" not in out                                 # … and the guard still wins
    assert not any("Yes, switch to Sonnet 5" in line for line in out)
    assert out == claude_transcript.parse(pane.text_lines())   # same as the uncoloured parse


def test_a_real_claude_choice_dialog_carries_no_background_at_all():
    """What the auditor asked to be measured rather than assumed: is claude's REAL dialog highlight
    a padded block or a badge? Neither — recorded from a live `/model` picker, the dialog rows carry
    NO background whatsoever (0.00 coverage, selection marked by a foreground accent), so the
    padded-block relation cannot fire on a real dialog at all.

    The ordering above is still fixed rather than resting on this, because "the current version of
    one CLI happens not to paint it that way" is exactly the assumption this series keeps paying
    for. This test says what was measured; the test above says it does not matter."""
    pane = _load_raw("claude_live_choice_dialog")
    rows = ct.classify(pane)
    selected = [r for r in rows if "6. Opus" in r.text]
    assert selected, "the recorded dialog should contain the selected row"
    assert all(not r.padded and not r.bg_block for r in selected)
    assert all(r.kind != ct.MESSAGE for r in rows)
    assert "❯ user" not in claude_transcript.parse(pane.text_lines(), colours=rows)


def test_reparsing_with_colour_introduces_no_audit_leak_class():
    """Acceptance bullet 4, run the only way it can actually measure THIS work.

    `scripts/audit_chat_leaks.py` scans STORED chats — which are produced by the archive sweep, and
    the card's own Notes forbid putting colour on the sweep. So the script's number measures the
    FALLBACK path and cannot move because of an opt-in path nothing calls (the tension is written
    down in docs/reference/COLOUR_PARSING.md; the live numbers are in the handoff).

    What CAN be measured is the audit's detectors run over captures re-parsed WITH colour, and that
    is this test. Note what it does and does not claim: the two leaks colour removes from the real
    opencode pane (tool output and `Click to expand` archived as typed turns) are not among the
    audit's nine classes, so the detectors score both parses zero — the count cannot show the win,
    and `test_colour_removes_two_real_leaks_from_a_real_opencode_transcript` is what does. What
    this pins is the other direction, which the count CAN show: colour must not introduce a class
    the shape rules kept out."""
    import importlib.util

    from observatory.transcript_merge import _transcript_turns
    spec = importlib.util.spec_from_file_location(
        "audit_chat_leaks", Path(__file__).resolve().parent.parent / "scripts"
        / "audit_chat_leaks.py")
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)

    def classes(lines, runtime):
        turns = _transcript_turns(lines)
        found = []
        for det in audit._DETECTORS:
            found.extend(cls for cls, _role, _s in det(turns, runtime))
        return sorted(found)

    for stem, runtime, parse, marked in (
            ("claude_live_user_and_prose", "claude", claude_transcript.parse, False),
            ("claude_live_choice_dialog", "claude", claude_transcript.parse, False),
            ("opencode_live_probe", "opencode", opencode_screen.parse, True)):
        pane = _load_raw(stem)
        lines = pane.text_lines()
        colours = ct.classify(pane, gutter_marker=marked)
        before, after = classes(parse(lines), runtime), classes(parse(lines, colours=colours),
                                                                runtime)
        assert not set(after) - set(before), f"{stem}: colour introduced {set(after) - set(before)}"
        assert len(after) <= len(before), f"{stem}: colour increased leak counts"


# ── the contract ─────────────────────────────────────────────────────────────

def test_colour_classification_is_never_wired_into_the_sweep_or_ptyd():
    """Same contract as the render itself (tests/test_colour_render.py): rendering a ring through pyte
    is far heavier than the stripped capture the archive sweep takes every ~8s across every pane, so
    this runs only on an explicit request. Pinned as a test because it is the kind of contract that
    erodes by accident — someone wires it into the sweep "just to get better chat" and every pane
    pays. `holo_terminal.capture_attrs` is the intended door, and it is opt-in per call."""
    root = Path(__file__).resolve().parent.parent
    offenders = []
    for path in _area_py_files("runtime", "api"):
        if "colour_transcript" in path.read_text(encoding="utf-8", errors="replace"):
            offenders.append(str(path.relative_to(root)))
    assert not offenders, f"colour classification must not run on the sweep/API: {offenders}"

    in_ptyd = [str(p) for p in _ptyd_py_files()
               if "colour_transcript" in p.read_text(encoding="utf-8", errors="replace")]
    assert not in_ptyd, f"ptyd must stay a dumb byte pipe: {in_ptyd}"


def test_the_never_wired_scans_walk_the_tree_they_claim():
    """Both scans above passed with no guard of their own: a root mistake or an
    over-eager filter would scan zero files and report the contract as holding. The
    scanned sets must equal an independent recount of the same scopes (os.walk pruned
    by bare dir NAME — root-relative by construction), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    root = Path(__file__).resolve().parent.parent
    assert_sweep_matches_recount(
        _area_py_files("runtime", "api"),
        recount_tree_files([root / "runtime", root / "api"], suffixes=(".py",)),
        what="the colour-classification api+runtime never-wired scan")
    ptyd = root.parent / "pty_terminal"
    assert ptyd.is_dir(), "pty_terminal/ missing from this checkout — the ptyd scan is vacuous"
    assert_sweep_matches_recount(
        _ptyd_py_files(),
        recount_tree_files([ptyd], suffixes=(".py",)),
        what="the colour-classification ptyd never-wired scan")


def test_capture_attrs_degrades_to_none_and_never_raises(monkeypatch):
    """Every failure — ptyd down, session gone, pyte missing — must read as "no colour available,
    fall back", never as an empty transcript and never as an exception on the caller's boundary."""
    from observatory import holo_terminal

    monkeypatch.setattr(holo_terminal.ptyd_client, "get_session", lambda sid: None)
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot",
                        lambda *a, **k: "")
    assert holo_terminal.capture_attrs("nope") is None
    assert holo_terminal.capture_attrs(None) is None


def test_capture_attrs_renders_attributes_when_ptyd_answers(monkeypatch):
    """The additive capture path itself: raw ring in, attribute-carrying grid out. `capture()` is
    untouched — a new function, never a new mode of the shared one."""
    from observatory import holo_terminal

    monkeypatch.setattr(holo_terminal.ptyd_client, "get_session",
                        lambda sid: {"cols": 40, "rows": 3})
    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot",
                        lambda *a, **k: "plain \x1b[38;2;255;0;0mred\x1b[0m")
    pane = holo_terminal.capture_attrs("s1")
    assert pane is not None and pane.runs_for("red")[0].fg == "ff0000"
