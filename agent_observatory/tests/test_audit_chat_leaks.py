"""Locks the stored-chat leak audit (scripts/audit_chat_leaks.py).

The audit's value is entirely in its SIGNAL-TO-NOISE. A detector that fires on ordinary traffic
teaches everyone to ignore the report, which is worse than having no report — so every detector
here is pinned from BOTH sides: it must catch the real leak that motivated it, and it must stay
silent on the lookalike that nearly tripped it in the live corpus.
"""
import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "audit_chat_leaks.py"


@pytest.fixture(scope="module")
def audit():
    spec = importlib.util.spec_from_file_location("audit_chat_leaks", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _classes(audit, turns, runtime="claude"):
    found = []
    for det in audit._DETECTORS:
        found.extend(cls for cls, _role, _s in det(turns, runtime))
    return found


# ---- dialog options archived as a user turn ---------------------------------

def test_catches_a_choice_dialog_stored_as_a_user_turn(audit):
    turns = [["❯ user", "1. Yes, switch to Sonnet 5", "2. No, go back"]]
    assert "dialog_as_user" in _classes(audit, turns)


def test_a_user_writing_a_numbered_list_is_not_a_dialog(audit):
    """The live corpus tripped this: an operator's own numbered analysis is prose, not a menu."""
    turns = [["❯ user", "3. Class 1 is sweep-global, proven, not fixed here.",
              "The asymmetry is the proof: prefix implies completion."]]
    assert "dialog_as_user" not in _classes(audit, turns)
    assert "dialog_as_user" not in _classes(audit, [["❯ user", "1. do the thing"]])


# ---- status rows promoted to prose ------------------------------------------

def test_catches_a_working_status_row_stored_as_prose(audit):
    turns = [["● assistant", "Running 2 shell commands · 2s…"],
             ["● assistant", "Reading 1 file, running 5 shell commands · 2s…" + " " * 20 + "(2m 15s)"]]
    assert _classes(audit, turns).count("status_leak") == 2


def test_real_prose_is_not_a_status_leak(audit):
    turns = [["● assistant", "I read 5 files to confirm the behaviour."],
             ["● assistant", "Reading 5 files to confirm the parser is right"]]
    assert "status_leak" not in _classes(audit, turns)


def test_status_detector_is_scoped_to_the_runtime_whose_predicate_it_reuses(audit):
    """Only claude's predicate is reused verbatim; guessing at other CLIs' status grammars would
    be exactly the over-reach this audit exists to measure."""
    turns = [["● assistant", "Running 2 shell commands · 2s…"]]
    assert "status_leak" not in _classes(audit, turns, runtime="codex")


# ---- mid-repaint torn rows ---------------------------------------------------

def test_catches_a_torn_row(audit):
    turns = [["● assistant", "108+from note:lstre= \"\"port dataclass"],
             ["● assistant", "if marker_rx is None:ed PTY ring so the whole turn remains parseable"]]
    assert _classes(audit, turns).count("torn_row") == 2


def test_ordinary_prose_and_code_are_not_torn(audit):
    turns = [["● assistant", "I fixed the parser and the tests now pass."],
             ["● assistant", "The ratio is 3:1 and the result holds."]]
    assert "torn_row" not in _classes(audit, turns)


# ---- object reprs ------------------------------------------------------------

def test_catches_an_object_repr_stored_as_speech(audit):
    turns = [["❯ user", "Hypothesis(score=0.0, text='', dec_out=None, timestamp=[])"]]
    assert "object_repr" in _classes(audit, turns)


def test_leaked_source_code_is_not_counted_as_an_object_repr(audit):
    """A gutter-numbered code row that calls a constructor belongs to the code/torn class —
    double-counting it here would overstate this class and hide the real owner."""
    turns = [["● assistant", '769      V.Profile(runtime="grok", boot_s=0, poll_s=0.01)']]
    assert "object_repr" not in _classes(audit, turns)


# ---- repeated turns ----------------------------------------------------------

def test_catches_an_adjacent_repeated_turn(audit):
    turns = [["❯ user", "hi"], ["❯ user", "hi"]]
    assert "repeated_turn" in _classes(audit, turns)


def test_a_message_resent_later_in_the_session_is_not_a_repeat(audit):
    """Adjacent-only on purpose: a genuinely re-sent message is a real turn, and flagging it
    would make the audit cry wolf on normal traffic."""
    turns = [["❯ user", "yes"], ["● assistant", "done"], ["❯ user", "yes"]]
    assert "repeated_turn" not in _classes(audit, turns)


# ---- end to end --------------------------------------------------------------

def test_audit_chat_never_raises_on_an_unreadable_chat(audit):
    """One bad chat must never sink a sweep over thousands."""
    assert audit.audit_chat("chat_does_not_exist_at_all", "claude") == []


def test_a_clean_transcript_reports_nothing(audit):
    turns = [["❯ user", "hi"], ["● assistant", "Hey! What can I help you with?"],
             ["❯ user", "tell a story"], ["● assistant", "A junior sysadmin inherited a server room."]]
    assert _classes(audit, turns) == []


# ---- growing-prefix duplication ----------------------------------------------

def test_catches_a_reply_captured_while_it_was_still_growing(audit):
    """Each sweep of an in-progress reply is a SUPERSET of the last, so the store's
    substring-dedup never fires and every sweep appends another rung."""
    part = "Here's one for you. The Lighthouse at the Edge of the Chart. There was a lighthouse"
    turns = [["● assistant", part],
             ["● assistant", part + " on a rock so far from anywhere that the mapmakers argued"],
             ["● assistant", part + " on a rock so far from anywhere that the mapmakers argued about it."]]
    assert _classes(audit, turns).count("growing_prefix") == 2   # the two unfinished rungs


def test_two_distinct_replies_are_not_a_growth_ladder(audit):
    turns = [["● assistant", "The first reply is entirely its own thing and reasonably long."],
             ["● assistant", "The second reply shares nothing with it and is also quite long."]]
    assert "growing_prefix" not in _classes(audit, turns)


def test_a_user_turn_prefixing_a_later_one_is_ordinary_typing(audit):
    """Scoped to assistant turns: a person refining a prompt is not a capture artifact."""
    turns = [["❯ user", "run the audit over the stored chats please"],
             ["❯ user", "run the audit over the stored chats please and show the worst panes"]]
    assert "growing_prefix" not in _classes(audit, turns)


# ---- TUI chrome archived as a user turn --------------------------------------

def test_catches_the_composer_keybind_hint_stored_as_a_user_turn(audit):
    """Found by inspecting a run the audit had just called CLEAN: the composer's own hint wears
    the `❯` glyph, so it was archived as words the operator typed — and the phantom turn then
    desynchronised the ordinal alignment, storing the real prompt beside it twice."""
    turns = [["❯ user", "name small work py game"],
             ["❯ user", "Press up to edit queued messages"]]
    assert "chrome_as_user" in _classes(audit, turns)


def test_prose_that_mentions_pressing_a_key_is_not_chrome(audit):
    turns = [["❯ user", "you can press up to see history, right?"],
             ["● assistant", "Press up to edit queued messages is a hint the CLI prints."]]
    assert "chrome_as_user" not in _classes(audit, turns)


# ---- the classes the audit was blind to (found by reading turns, not by the tool) ----

def test_catches_a_tool_header_stored_as_prose(audit):
    """The audit called pane cbcd3ebb3614 CLEAN while its chat held these — the third time in one
    session that reading the turns beat the audit's verdict."""
    turns = [["● assistant", "Stop Task"],
             ["● assistant", "Edit Notebook(/tmp/x/scratchpad/t.ipynb)"]]
    assert _classes(audit, turns).count("tool_header_as_prose") == 2


def test_a_sentence_opening_with_a_tool_name_is_not_a_header(audit):
    turns = [["● assistant", "Stop Task is the tool I used to halt it."],
             ["● assistant", "Read the file and tell me what it says."],
             ["● assistant", "main"]]
    assert "tool_header_as_prose" not in _classes(audit, turns)


def test_catches_the_mcp_spinner_ladder(audit):
    """One of these is a leak; five is the dedup being defeated. The count is the signal."""
    turns = [["● assistant", f"Calling example-mcp-vault · {t}…"] for t in ("11s", "20s", "28s")]
    assert _classes(audit, turns).count("spinner_ladder") == 3


def test_the_spinner_is_not_also_counted_as_a_status_leak(audit):
    """It matches both predicates now; counting it twice inflates both classes and hides which one
    owns the row — the same double-count already avoided for gutter rows vs object_repr."""
    turns = [["● assistant", "Calling example-mcp-vault · 11s…"]]
    found = _classes(audit, turns)
    assert found == ["spinner_ladder"]


def test_prose_beginning_with_calling_is_not_a_spinner(audit):
    turns = [["● assistant", "I'm calling the API now to check"],
             ["● assistant", "Calling it done for today"]]
    assert "spinner_ladder" not in _classes(audit, turns)


# ---- --dir must not report a FALSE clean ------------------------------------

def test_dir_pointed_at_another_store_refuses_instead_of_reporting_clean(audit, tmp_path,
                                                                        monkeypatch, capsys):
    """`--dir` only ever chose which FILES to list; `audit_chat` reads the turns back through
    `chat_history.store`, which always reads the CONFIGURED store. So pointing --dir at any other
    store made every chat come back EMPTY and the audit printed "CLEAN — no known leak classes
    found" over a corpus it had never actually read.

    That is the worst failure mode a leak audit has: this card's own acceptance check was first
    reported green off exactly this, and the real store had 34 findings. It now refuses loudly.
    """
    other = tmp_path / "chat_history"
    other.mkdir()
    (other / "chat_20260720_000000_deadbeef.md").write_text("---\nruntime: claude\n---\n",
                                                            encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["audit_chat_leaks.py", "--dir", str(other)])
    assert audit.main() == 2
    err = capsys.readouterr().err
    assert "FALSE clean" in err and "OBSERVATORY_CHAT_HISTORY_DIR" in err
