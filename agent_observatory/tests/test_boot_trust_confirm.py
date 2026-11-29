"""The boot trust-menu confirm — `conveyor_engine.panes._confirm_trust`.

WHY THIS FILE EXISTS. The function answered ONE dialog, sent Enter, and returned True: "we sent
it", not "it worked". claude 2.1.222 in a fresh directory asks TWICE, and the second menu is
INVERTED — the selected row is the one that quits:

    ❯ 1. Yes, I trust this folder        then        ❯ 1. No, exit
      2. No, exit                                      2. Yes, I accept

So a confined corpus collection reported `trust confirm True`, then typed its entire six-step
journey into a modal dialog. The screen never changed again and the run captured ONE frame where
the shipped fixture has 61. Nothing errored, nothing warned — the only symptom was a number.

Two properties are graded here, and the second is the one that was missing:
  * the affirmative is chosen BY ROW, not by a fixed keypress. "Press up if the cursor is on the
    decline row" is correct for the first menu and wrong for the second, where the affirmative is
    below the cursor rather than above it.
  * True means the dialog is GONE. A confirm that reports success while a menu is still on screen
    is the same shape as every other record this card has had to correct.
"""
from __future__ import annotations

import re

import pytest

from conveyor_engine import panes

TRUST_1 = """ Do you trust the files in this folder?

 /tmp/journey-ws-abc/ws

 Claude Code'll be able to read, edit, and execute files here.

 ❯ 1. Yes, I trust this folder
   2. No, exit

 Enter to confirm · Esc to cancel"""

#: THE SECOND MENU, verbatim in shape from a live claude 2.1.222 pane: the decline is item 1 AND
#: carries the cursor, so a bare Enter here quits the CLI.
TRUST_2 = """ Do you accept the terms?

  ❯ 1. No, exit
    2. Yes, I accept

  Enter to confirm · Esc to cancel"""

SETTLED = """ ▐ Welcome back

 > try "edit <filepath> to..."

 ? for shortcuts"""


_CURSOR_ROW = re.compile(r"^(\s*)([>\u276f]\s*)(.*)$")


def _is_option(line: str) -> bool:
    text = re.sub(r"^\s*([>\u276f]\s*)?(\d+[.)]\s+)?", "", line).lower()
    return bool(panes._TRUST_OPT.match(text))


def _move_cursor(screen: str, step: int) -> str:
    """Move the menu cursor ``step`` option rows, the way a real CLI answers an arrow key."""
    lines = screen.splitlines()
    opts = [i for i, line in enumerate(lines) if _is_option(line)]
    cur = next((i for i in opts if _CURSOR_ROW.match(lines[i])), None)
    if cur is None:
        return screen
    to = opts[max(0, min(len(opts) - 1, opts.index(cur) + step))]
    m = _CURSOR_ROW.match(lines[cur])
    lines[cur] = m.group(1) + " " * len(m.group(2)) + m.group(3)
    body = lines[to].lstrip()
    indent = lines[to][: len(lines[to]) - len(body)]
    lines[to] = indent[:-2] + "\u276f " + body if len(indent) >= 2 else "\u276f " + body
    return "\n".join(lines)


class _Pane:
    """A pane that advances through a scripted sequence of screens as keys arrive.

    Arrow keys move the cursor on the current screen, as a real menu does. An Enter on a row
    worded as a DECLINE quits the CLI (``quit``), which is what kills a real pane. ``redraws``
    undoes that many arrow moves, the way claude 2.1.306 redraws its menu while it boots.
    """

    def __init__(self, screens, redraws: int = 0):
        self.screens = list(screens)
        self.keys: list = []
        self.quit = False
        self.redraws = redraws

    def capture(self, _sid, lines=None):
        return self.screens[0]

    def send(self, _sid, key=None, **_kw):
        self.keys.append(key)
        if key in ("down", "up"):
            if self.redraws:
                self.redraws -= 1             # the boot redraw puts the cursor back
                return
            self.screens[0] = _move_cursor(self.screens[0], 1 if key == "down" else -1)
        if key == "enter":
            rows, cursor_at, _affirm = panes._trust_menu_rows(self.screens[0])
            if rows and cursor_at is not None \
                    and any(d in rows[cursor_at] for d in panes._TRUST_DECLINE):
                self.quit = True
            if len(self.screens) > 1:
                self.screens.pop(0)


@pytest.fixture
def pane(monkeypatch):
    made = {}

    def _install(screens, redraws: int = 0):
        p = _Pane(screens, redraws=redraws)
        monkeypatch.setattr(panes.holo_terminal, "capture", p.capture)
        monkeypatch.setattr(panes.actions, "send_to_pane_by_id", p.send)
        monkeypatch.setattr(panes.time, "sleep", lambda *_a, **_k: None)
        made["p"] = p
        return p

    return _install


def test_both_dialogs_are_answered_and_the_affirmative_is_chosen_by_row(pane):
    """THE DEFECT, executed. One Enter left the pane on the second menu with the quit row
    selected; every later keystroke went into a dialog."""
    p = pane([TRUST_1, TRUST_2, SETTLED])
    assert panes._confirm_trust("sid") is True
    assert p.screens[0] is SETTLED, "the confirm returned while a dialog was still on screen"
    assert p.keys.count("enter") == 2, f"only answered {p.keys.count('enter')} dialog(s)"
    # first menu: cursor already on the affirmative (row 1) — no movement
    # second menu: affirmative is row 2, BELOW the cursor, so the fixed "up" was wrong
    assert "down" in p.keys, (
        "the affirmative was not selected by row — a fixed keypress is correct for the first "
        "menu and quits the CLI on the second")


def test_a_cursor_on_a_decline_row_ABOVE_the_affirmative_moves_up(pane):
    """The original lesson, kept: antigravity and codex both died on a bare Enter here."""
    inverted = """ Do you trust this folder?

 ❯ 1. No, exit
   2. Yes, I trust this folder
"""
    p = pane([inverted, SETTLED])
    assert panes._confirm_trust("sid") is True
    assert "down" in p.keys and p.keys.index("down") < p.keys.index("enter")


def test_a_pane_with_no_dialog_at_all_settles_without_pressing_anything(pane):
    p = pane([SETTLED])
    assert panes._confirm_trust("sid") is True
    assert p.keys == [], "keys were sent to a pane that never asked anything"


def test_a_dialog_that_never_clears_reports_FAILURE(pane):
    """The claim is "the dialog is gone". A menu that survives every Enter must not come back as
    True — that is exactly the false report that cost a corpus collection."""
    p = pane([TRUST_1])                    # never advances: pop is guarded on len > 1
    # each answer costs two looks: one to see the menu hold still, one to press Enter
    assert panes._confirm_trust("sid", tries=6) is False
    assert p.keys.count("enter") == 3


def test_the_second_menus_wording_is_recognised_as_a_trust_marker():
    """`yes, i accept` was not in the marker set, so the second dialog was invisible to the
    detector even after the loop was fixed."""
    assert any(m in TRUST_2.lower() for m in panes._TRUST_MARKERS)
    assert any(d in TRUST_2.lower() for d in panes._TRUST_DECLINE)


def test_the_row_matcher_still_sees_NUMBERED_rows():
    """The numbered form is claude's and codex's case — run 2026-07-11_0002, where a numbered
    menu ate the bootstrap's digits and quit. The bare-row fallback below must not cost it."""
    numbered = ["❯ 1. Yes, I trust this folder", "  2. No, exit"]
    assert all(panes._TRUST_ROW.match(line) for line in numbered)


#: antigravity's trust menu, verbatim in shape from the live 2026-08-09 pane: NO numbers, and
#: the cursor on the affirmative — the combination the pre-fix code answered with a blind Enter.
AGY_TRUST = """ Do you trust the files in this folder?

 /tmp/journey-ws-abc/ws

 > Yes, I trust this folder
   No, exit
"""

#: the same menu with the cursor on the DECLINE row — where a bare Enter QUITS the CLI.
AGY_TRUST_CURSOR_ON_DECLINE = """ Do you trust the files in this folder?

 > No, exit
   Yes, I trust this folder
"""

#: a settled screen that merely MENTIONS trust — no cursor, no option rows. The pre-fix loop
#: hammered Enter into this twenty times and reported False on a pane that had reached its
#: prompt (measured live 2026-08-09).
AGY_SETTLED = """ ✓ trust this folder: /tmp/journey-ws-abc/ws

 > ask antigravity anything"""


def test_an_UNNUMBERED_menu_is_answered_by_row_not_by_a_blind_enter(pane):
    """THE DEFECT, fixed. antigravity's menu matched `_TRUST_MARKERS` and then nothing else:
    row selection was skipped and a bare Enter went in — correct only because the cursor
    happened to sit on the affirmative. Now the bare menu is PARSED and the affirmative is
    selected by row; with the cursor already on it, exactly one Enter goes and no arrows."""
    p = pane([AGY_TRUST, SETTLED])
    assert panes._confirm_trust("sid") is True
    assert p.screens[0] is SETTLED, "the confirm returned while the dialog was still on screen"
    assert p.keys == ["enter"], f"expected one Enter on the affirmative row, sent {p.keys}"


def test_an_UNNUMBERED_menu_with_the_cursor_on_the_DECLINE_row_moves_first(pane):
    """The hazard the docstring's row selection exists for, in antigravity's shape: a bare
    Enter here quits the CLI. The cursor must arrive on the affirmative BEFORE any Enter."""
    p = pane([AGY_TRUST_CURSOR_ON_DECLINE, SETTLED])
    assert panes._confirm_trust("sid") is True
    assert p.keys == ["down", "enter"], (
        f"the affirmative was not selected by row on an unnumbered menu — sent {p.keys}")


def test_the_question_line_is_not_mistaken_for_a_menu_row():
    """"Do you trust the files in this folder?" contains 'trust'; the anchored option wording
    exists so only real option rows count, with the cursor on one of them."""
    rows, cursor_at, affirm_at = panes._trust_menu_rows(AGY_TRUST)
    assert rows == ["yes, i trust this folder", "no, exit"]
    assert (cursor_at, affirm_at) == (0, 0)
    rows, cursor_at, affirm_at = panes._trust_menu_rows(AGY_TRUST_CURSOR_ON_DECLINE)
    assert rows == ["no, exit", "yes, i trust this folder"]
    assert (cursor_at, affirm_at) == (0, 1)


def test_a_settled_screen_that_MENTIONS_trust_is_not_answered_again(pane):
    """True means the dialog is GONE. Once a dialog has been answered, a marker match with no
    selectable rows is residual text, not a menu: return True, do not hammer Enter into a ready
    prompt until tries run out — the False report measured live on antigravity."""
    p = pane([AGY_TRUST, AGY_SETTLED])
    assert panes._confirm_trust("sid") is True
    assert p.keys.count("enter") == 1, (
        f"answered the settled screen as if it were still a dialog — sent {p.keys}")


#: claude 2.1.306's trust menu, verbatim in shape from the live pane of run 2026-10-30_0004: NO
#: numbers, the DECLINE listed first and carrying the cursor.
CLAUDE_2_1_306 = """ Accessing workspace:

 /home/user/Example_bot_app_demo/main_package__/.train-worktrees/2026-10-30_0004

 Quick safety check: Is this a project you created or one you trust? (Like your own code, a
 well-known open source project, or work from your team). If not, take a moment to review
 what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 Security guide

 \u276f No, exit
   Yes, I trust this folder

 Enter to confirm \u00b7 Esc to cancel"""


def test_a_menu_that_REDRAWS_while_booting_never_gets_an_Enter_on_the_decline_row(pane):
    """THE DEFECT, run 2026-10-30_0004. claude redraws its trust menu while it boots and the
    redraw puts the cursor back on "No, exit". The old loop pressed down, did not look again,
    and pressed Enter: the redraw had undone the move, Enter chose "No, exit", the coder pane
    quit with exit 1 before its briefing. Enter must go only on a screen whose cursor IS on the
    affirmative."""
    p = pane([CLAUDE_2_1_306, SETTLED], redraws=1)
    assert panes._confirm_trust("sid") is True
    assert not p.quit, f"Enter landed on the decline row — the CLI quit (keys {p.keys})"
    assert p.keys == ["down", "down", "enter"], f"sent {p.keys}"


def test_claude_2_1_306_menu_is_parsed_with_the_decline_first():
    rows, cursor_at, affirm_at = panes._trust_menu_rows(CLAUDE_2_1_306)
    assert rows == ["no, exit", "yes, i trust this folder"]
    assert (cursor_at, affirm_at) == (0, 1)


def test_no_key_goes_in_before_the_menu_has_held_still(pane, monkeypatch):
    """The first frame of a booting menu is not answered: one settle wait comes first."""
    waits: list = []
    p = pane([CLAUDE_2_1_306, SETTLED])
    monkeypatch.setattr(panes.time, "sleep", lambda s, *_a, **_k: waits.append((s, list(p.keys))))
    assert panes._confirm_trust("sid") is True
    assert waits[0] == (panes._TRUST_SETTLE_S, []), "a key went in before the settle wait"
    assert not p.quit
