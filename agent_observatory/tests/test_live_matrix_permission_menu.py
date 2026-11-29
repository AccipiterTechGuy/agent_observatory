"""The journey driver's permission-menu answerer, pinned to the REAL menu claude paints.

WHY THIS FILE EXISTS. The 8a file steps ask the CLI to create/modify/delete a file, and a CLI
spawned in its interactive permission mode (``AGENT_ARGV`` leaves claude/codex/opencode/hermes
bare by design) answers with a per-file approval menu. That menu is byte-stable, so ``wait_idle``
settles on it and the step used to read "done" with the tool call UNAPPROVED — and the next
step's ``wait_ready`` then refused, because a menu swallows its probe. The driver now answers
such menus BY ROW, the way ``_confirm_trust`` answers the boot trust menu.

WHAT IS PINNED. ``_permission_menu`` must (a) fire on the real claude 2.1.226 approval menu
(captured live 2026-08-10 through V2 ptyd, sandboxed spawn, 122x43), (b) pick the affirmative
BY ROW, never by number, (c) refuse a settled screen that merely QUOTES a menu (no live footer),
(d) refuse a menu whose cursor sits on no option row, and (e) never call a decline row the
affirmative. ``_journey_steps_done`` must not count a step that ended on a refused menu.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_OBS = Path(__file__).resolve().parents[1]

#: claude 2.1.226's create-approval menu, captured live 2026-08-10 (sandboxed spawn through V2
#: ptyd, 122x43). The selector glyph sits on row 1.
CLAUDE_CREATE_MENU = "\n".join([
    "❯ ",
    "  Create file",
    "  snake_zq.py",
    "  ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌",
    "   1 def tick():",
    "   2     return \"ZQ_CREATE_4417\"",
    "  ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌",
    "  Do you want to create snake_zq.py?",
    "  ❯ 1. Yes",
    "    2. Yes, allow all edits during this session (shift+tab)",
    "    3. No",
    "",
    "  Esc to cancel · Tab to amend",
])

#: The same menu with the cursor moved onto the decline row — the bare-Enter hazard.
CLAUDE_MENU_CURSOR_ON_NO = CLAUDE_CREATE_MENU.replace("❯ 1. Yes", "  1. Yes").replace(
    "    3. No", "  ❯ 3. No")

#: A settled transcript QUOTING the menu: ask line and rows present, footer gone (the reply
#: scrolled it off). Must NOT be answered as a menu.
QUOTED_MENU_NO_FOOTER = "\n".join([
    "The CLI asked: Do you want to create snake_zq.py?",
    "  ❯ 1. Yes",
    "    2. Yes, allow all edits during this session (shift+tab)",
    "    3. No",
    "and then waited for approval.",
])

#: An ordinary idle input line — no menu at all.
IDLE_INPUT_LINE = "\n".join([
    "✻ Baked for 5s",
    "─" * 40,
    "❯ ",
    "─" * 40,
    "  ⏸ manual mode on · ? for shortcuts",
])


@pytest.fixture(scope="module")
def lm():
    """``scripts/live_matrix.py`` loaded as a module (it is a script, not a package member)."""
    spec = importlib.util.spec_from_file_location(
        "live_matrix_perm_menu", _OBS / "scripts" / "live_matrix.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop(spec.name, None)


def test_real_claude_menu_parses_with_affirmative_row(lm):
    menu = lm._permission_menu(CLAUDE_CREATE_MENU)
    assert menu is not None
    kind, rows, cursor_at, affirm_at = menu
    assert kind == "numbered"
    assert cursor_at == 0                    # ❯ sits on "1. Yes"
    assert affirm_at == 0                    # and that row IS the affirmative
    assert any(r.startswith("no") for r in rows)   # the decline row was seen, not answered


def test_cursor_on_decline_still_finds_the_affirmative_row(lm):
    menu = lm._permission_menu(CLAUDE_MENU_CURSOR_ON_NO)
    assert menu is not None
    kind, rows, cursor_at, affirm_at = menu
    assert kind == "numbered"
    assert rows[cursor_at].startswith("no")
    assert rows[affirm_at].startswith("yes")
    assert cursor_at != affirm_at           # the answerer must MOVE, never bare-Enter


def test_quoted_menu_without_footer_is_not_a_menu(lm):
    assert lm._permission_menu(QUOTED_MENU_NO_FOOTER) is None


def test_idle_input_line_is_not_a_menu(lm):
    assert lm._permission_menu(IDLE_INPUT_LINE) is None


def test_answerer_refuses_a_cursor_too_far_from_the_affirmative(lm):
    calls = []
    menu = ("numbered", ["yes", "maybe", "perhaps", "possibly", "no"], 4, 0)
    # cursor 4 rows from the affirmative: refused, and NOTHING is typed
    orig = lm._type
    lm._type = lambda sid, data: calls.append(data)
    try:
        assert lm._answer_permission_menu("sid", menu) is False
        assert calls == []
    finally:
        lm._type = orig


def test_answerer_walks_one_row_down_and_enters(lm):
    calls = []
    orig = lm._type
    lm._type = lambda sid, data: calls.append(data)
    try:
        assert lm._answer_permission_menu("sid", ("numbered", ["yes", "no"], 1, 0)) is True
    finally:
        lm._type = orig
    assert calls == ["\x1b[A", "\r"]


#: grok 0.2.103's approval menu, captured live 2026-08-11 (sandboxed spawn through V2 ptyd,
#: 122x43). Digit-select with (●)/(○) option rows and a `:select` footer.
GROK_EDIT_MENU = "\n".join([
    "",
    "    ◆ Run Write `/tmp/journey-ws-kfc886gs/ws/snake_zq.py` 5.5s          7.7s ⇣13.1k [stop]",
    "",
    "  ┃",
    "  ┃  Allow Edit to /tmp/journey-ws-kfc886gs/ws/snake_zq.py?",
    "  ┃",
    "  ┃  1 (●) Yes, and don't ask again for anything (always-approve mode)",
    "  ┃  2 (○) Yes, allow all edits during this session",
    "  ┃  3 (○) Yes",
    "  ┃  4 (○) No, reject (type to add feedback)",
    "  ┃",
    "  1/4:select  │  Ctrl+o:always-approve  │  Ctrl+c:cancel",
])

#: The same menu quoted in a settled transcript: no footer, not answerable.
GROK_MENU_NO_FOOTER = "\n".join([
    "  ┃  Allow Edit to /tmp/ws/snake_zq.py?",
    "  ┃  1 (●) Yes, and don't ask again for anything (always-approve mode)",
    "  ┃  3 (○) Yes",
    "  ┃  4 (○) No, reject (type to add feedback)",
])


def test_grok_menu_detected_and_answered_with_always_approve(lm):
    menu = lm._permission_menu(GROK_EDIT_MENU)
    assert menu == ("grok_digit", "\x0f")    # Ctrl+o: the operator's own posture, and
    # unprintable by construction — the digit "1" leaked into the composer and prefixed the
    # next prompt live (run 2026-08-11); a control chord cannot.
    calls = []
    orig = lm._type
    lm._type = lambda sid, data: calls.append(data)
    try:
        assert lm._answer_permission_menu("sid", menu) is True
    finally:
        lm._type = orig
    assert calls == ["\x0f"]
    assert all(not c.isprintable() for call in calls for c in call)


def test_grok_menu_without_footer_is_not_a_menu(lm):
    assert lm._permission_menu(GROK_MENU_NO_FOOTER) is None


def test_steps_done_excludes_menu_declined(lm):
    steps = [
        {"step": "story", "went_idle": True, "sent": True},
        {"step": "code_create", "went_idle": True, "sent": True, "menus_answered": 1},
        {"step": "code_modify", "went_idle": True, "sent": True, "menu_declined": True},
        {"step": "code_delete", "went_idle": True, "sent": False},
    ]
    assert lm._journey_steps_done(steps) == 2
