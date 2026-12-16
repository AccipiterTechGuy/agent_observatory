"""The PTY-boundary input ledger — what a person SENT, recorded where it is still exact.

Chat history has been reconstructing user turns by parsing the screen, and a live corpus of all
eight agent CLIs says the screen cannot carry that information: codex never paints the submitted
prompt, claude tears it mid-repaint into the model's own prose, grok shows one turn at a time and
antigravity merges identical prompts by text. Both routes into a pane — the Live Session composer
over ``POST /sessions/{sid}/input`` and the Terminal page over ``/attach/{sid}`` — converge on
``PtySession.write_async``, and THERE the bytes are still the bytes.

The load-bearing field is ``seq``. Turn identity has been the whole problem in this area: an old
echo re-rendering on screen and the same sentence genuinely sent twice look identical to any text
comparison. A monotonic per-session counter tells them apart without comparing text at all.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ptyd.input_ledger import DIRECT, SENDBOX, InputLedger, is_human  # noqa: E402


def _texts(events):
    return [e["text"] for e in events]


def _delivered(led, raw, source=DIRECT, atomic=False):
    """assemble + commit — one write that LANDED. The two steps are separate precisely so an
    undelivered write can be rolled back instead of recorded."""
    staged = led.assemble(raw, source, atomic=atomic)
    return led.commit(staged[0], source)


def test_a_composer_line_is_one_event_with_its_source():
    led = InputLedger()
    out = _delivered(led, b"tell me a story\r", SENDBOX, atomic=True)
    assert _texts(out) == ["tell me a story"]
    assert out[0]["source"] == SENDBOX and out[0]["seq"] == 1
    assert out[0]["at"] > 0


def test_keystrokes_assemble_into_one_event():
    """The Terminal page sends one byte at a time; nothing is emitted until Enter."""
    led = InputLedger()
    for ch in b"hello":
        assert _delivered(led, bytes([ch])) == []
    assert _texts(_delivered(led, b"\r")) == ["hello"]


def test_the_same_text_through_both_doors_is_two_events():
    """THE case every text-based scheme fails. Same bytes, different doors, and — critically —
    different seq: identity is the send, not the sentence."""
    led = InputLedger()
    a = _delivered(led, b"hi\r", SENDBOX, atomic=True)
    b = _delivered(led, b"hi\r", DIRECT)
    assert (a[0]["seq"], a[0]["source"]) == (1, SENDBOX)
    assert (b[0]["seq"], b[0]["source"]) == (2, DIRECT)


def test_the_same_text_twice_through_one_door_is_two_events():
    led = InputLedger()
    _delivered(led, b"continue\r")
    out = _delivered(led, b"continue\r")
    assert out[0]["seq"] == 2
    assert [e["seq"] for e in led.since(0)] == [1, 2]


@pytest.mark.parametrize("raw, expected", [
    (b"helxx\x7f\x7flo\r", "hello"),          # backspace
    (b"helxx\b\blo\r", "hello"),              # the other backspace byte
    (b"scrap that\x15kept\r", "kept"),        # Ctrl-U kills the line
    (b"one two\x17three\r", "one three"),     # Ctrl-W kills the word
    (b"a\x1b[Ab\r", "ab"),                    # an arrow key is dropped, not typed
    (b"\x1b[200~pasted\x1b[201~\r", "pasted"),  # bracketed paste markers are not text
    (b"  padded  \r", "padded"),              # submitted text is stripped
])
def test_editing_keys_are_honoured(raw, expected):
    assert _texts(_delivered(InputLedger(), raw)) == [expected]


def test_an_abandoned_line_is_never_a_turn():
    """Ctrl-C abandons what was typed. Nothing was submitted, so nothing may be recorded — the
    unsubmitted-composer-text case, which the screen lane could only ever guess at."""
    led = InputLedger()
    assert _delivered(led, b"never sent\x03") == []
    assert led.since(0) == [] and led.seq == 0


def test_typing_without_enter_records_nothing_but_is_visible_as_pending():
    led = InputLedger()
    assert _delivered(led, b"still typing") == []
    assert led.since(0) == []
    assert led.pending() == "still typing"


def test_several_lines_in_one_write_each_get_an_event():
    """A paste of several lines submits several turns; each is its own event, in order."""
    out = _delivered(InputLedger(), b"first\rsecond\rthird\r")
    assert _texts(out) == ["first", "second", "third"]
    assert [e["seq"] for e in out] == [1, 2, 3]


def test_a_bare_submit_records_nothing():
    """Enter on an empty line is a control-only send — it must never create a turn."""
    assert _delivered(InputLedger(), b"\r\r\n", SENDBOX, atomic=True) == []


def test_since_is_the_exactly_once_contract():
    """The reader keeps the last seq it consumed, so a slow poll or a restart re-reads exactly
    what it missed and nothing it already holds — with no content comparison anywhere."""
    led = InputLedger()
    for word in (b"one\r", b"two\r", b"three\r"):
        _delivered(led, word)
    assert _texts(led.since(0)) == ["one", "two", "three"]
    assert _texts(led.since(1)) == ["two", "three"]
    assert _texts(led.since(3)) == []
    assert _texts(led.since(99)) == []


def test_the_ring_is_bounded_and_keeps_the_newest():
    led = InputLedger(cap=3)
    for i in range(10):
        _delivered(led, f"line{i}\r".encode())
    kept = led.since(0)
    assert _texts(kept) == ["line7", "line8", "line9"]
    assert [e["seq"] for e in kept] == [8, 9, 10]      # seq keeps counting past the cap


def test_undecodable_bytes_never_raise():
    """A ledger hiccup must not cost a keystroke: the write path calls this and ignores it."""
    led = InputLedger()
    _delivered(led, b"\xff\xfe\r")          # replacement chars, but never an exception
    assert _delivered(led, b"") == []


# ---- the three rules the reviewer caught the first cut breaking ---------------

def test_an_undelivered_write_records_nothing():
    """RULE 1. The PTY refused the bytes (ok=false, written=0, dropped=14) — so the operator's
    message never reached anybody, and the transcript must not claim it did. The first cut
    recorded BEFORE the write and had it as seq 1."""
    led = InputLedger()
    staged = led.assemble(b"never delivered\r", atomic=True)
    led.rollback(*staged[1:])                     # what the daemon does when complete is False
    assert led.since(0) == [] and led.seq == 0
    # …and the next, delivered message is still seq 1: a refused send spends no sequence number.
    assert _delivered(led, b"really sent\r", SENDBOX, atomic=True)[0]["seq"] == 1


def test_a_rolled_back_keystroke_write_restores_the_half_typed_line():
    led = InputLedger()
    _delivered(led, b"hel")
    staged = led.assemble(b"lo")                  # this write does not land
    led.rollback(*staged[1:])
    assert led.pending() == "hel"
    # …and the restored line is still THEIRS: rolling the text back without its authorship would
    # leave characters nobody wrote, and the next Enter would record nothing at all.
    assert _texts(_delivered(led, b"lo\r")) == ["hello"]


@pytest.mark.parametrize("source", ["", None, "crew", "conveyor", "loop_engine", "OBSERVATORY_SENDBOX"])
def test_only_a_declared_human_source_records_anything(source):
    """RULE 2. POST /input is not "the composer": it is also crew briefings, conveyor setup,
    /model, loop-engine commands and control keys — one funnel in observatory.actions. Machine
    traffic must leave no user turn, so the source is DECLARED, never inferred from the route."""
    assert is_human(source) is False
    led = InputLedger()
    assert led.commit(["a machine wrote this"], source) == []
    assert led.since(0) == [] and led.seq == 0


def test_a_multiline_message_is_ONE_turn():
    """RULE 3. The card requires multiline messages handled. One composer submission is one
    thing a person sent; the first cut split it into two turns."""
    out = _delivered(InputLedger(), b"first line\nsecond line\r", SENDBOX, atomic=True)
    assert _texts(out) == ["first line\nsecond line"]
    assert len(out) == 1


def test_a_bracketed_paste_keeps_its_newlines_as_one_turn():
    """The same rule for the terminal door: newlines INSIDE a paste are the paste's own text,
    and only the Enter after it submits."""
    led = InputLedger()
    out = _delivered(led, b"\x1b[200~line one\nline two\x1b[201~\r")
    assert _texts(out) == ["line one\nline two"]


def test_keystroke_enters_still_end_a_turn_each():
    """…while OUTSIDE a paste an Enter is still a submit, so two typed messages stay two."""
    led = InputLedger()
    _delivered(led, b"one\r")
    out = _delivered(led, b"two\r")
    assert [e["seq"] for e in led.since(0)] == [1, 2]
    assert _texts(out) == ["two"]


def test_the_composer_splits_text_and_enter_into_two_writes():
    """THE REAL PATH, on the real wire. The composer sends the MESSAGE (atomic: its newlines are
    text) and then, 0.15 s later to beat a TUI redraw race, the Enter that submits it — and that
    Enter is a KEYSTROKE, not a message of its own. Both halves declare the same human source,
    because the person who typed the text is the person whose click submitted it."""
    led = InputLedger()
    assert _delivered(led, b"tell me a story", SENDBOX, atomic=True) == []
    out = _delivered(led, b"\r", SENDBOX)                      # keystroke semantics
    assert _texts(out) == ["tell me a story"]
    assert out[0]["seq"] == 1 and out[0]["source"] == SENDBOX and "mixed" not in out[0]


def test_an_atomic_enter_still_closes_the_pending_message():
    """The one-call form (`{text, enter:true}`) still sends its Enter atomically. ptyd must accept
    either spelling — the wire flag says what the bytes ARE, and both are the same submission."""
    led = InputLedger()
    _delivered(led, b"tell me a story", SENDBOX, atomic=True)
    assert _texts(_delivered(led, b"\r", SENDBOX, atomic=True)) == ["tell me a story"]


# ---- WHO WROTE THE LINE (one line editor, many writers) ---------------------------------------

def test_a_line_a_machine_helped_type_is_marked_mixed():
    """A PTY has ONE input line. If a machine write left bytes in it — a /model that never got its
    Enter, a briefing whose Enter was dropped — the person's next message concatenates with them in
    the child's line editor, and that really is what gets submitted. It must not be quoted back as
    something the operator said: '/model gpt-5what is the weather' was nobody's sentence."""
    led = InputLedger()
    led.assemble(b"/model gpt-5", None, atomic=True)          # machine, no submit: bytes sit there
    out = _delivered(led, b"what is the weather\r", SENDBOX, atomic=True)
    assert out[0]["text"] == "/model gpt-5what is the weather"
    assert out[0]["mixed"] is True and out[0]["sources"] == ["", SENDBOX]
    assert out[0]["seq"] == 1          # it WAS submitted, so it is numbered and readable


def test_a_machine_enter_on_a_human_line_still_belongs_to_the_human():
    """Attribution follows the CHARACTERS, not the submit. A person typed the words; a machine
    only pressed Return."""
    led = InputLedger()
    _delivered(led, b"the words are mine", DIRECT)
    staged = led.assemble(b"\r", None)
    out = led.commit(staged[0], None)
    assert _texts(out) == ["the words are mine"]
    assert out[0]["source"] == DIRECT and "mixed" not in out[0]


def test_a_human_enter_on_a_machine_line_is_not_a_human_turn():
    """And the mirror: pressing Enter on a line a machine typed does not make its text yours."""
    led = InputLedger()
    led.assemble(b"/model gpt-5", None, atomic=True)
    assert _delivered(led, b"\r", SENDBOX) == []
    assert led.seq == 0                # no event, and no sequence number spent


@pytest.mark.parametrize("erase", [b"\x7f", b"\x15", b"\x17"], ids=["backspace", "ctrl-u", "ctrl-w"])
def test_bytes_the_operator_erased_before_sending_do_not_taint_the_turn(erase):
    """The other half of the shared line, and the reviewer's catch. A machine left a stray
    character; the operator ERASED it and typed their own sentence. What was submitted is theirs
    alone, so quoting it back to them is exactly right. Remembering every source that ever TOUCHED
    the line — instead of who wrote the characters that SURVIVED — made the erased writer permanent
    and quarantined a genuine operator turn as `mixed`."""
    led = InputLedger()
    led.assemble(b"x", None)                    # machine, no submit: the byte sits in the line
    _delivered(led, erase, DIRECT)              # the operator wipes it
    out = _delivered(led, b"hello\r", DIRECT)
    assert _texts(out) == ["hello"]
    assert out[0]["source"] == DIRECT and "mixed" not in out[0]


def test_a_partial_erase_still_leaves_the_machines_characters_in_the_turn():
    """Authorship shrinks with the text and no further. Two of the machine's characters are still
    in what was submitted, so the line is still not the operator's alone — the erase rule must not
    become a way to launder machine bytes into a person's words."""
    led = InputLedger()
    led.assemble(b"abc", None)
    _delivered(led, b"\x7f", DIRECT)            # only ONE character erased
    out = _delivered(led, b"hello\r", DIRECT)
    assert out[0]["text"] == "abhello"
    assert out[0]["mixed"] is True and out[0]["sources"] == ["", DIRECT]


def test_ctrl_w_stops_at_a_tab_exactly_as_the_childs_line_editor_does():
    """Ctrl-W deletes back to WHITESPACE, and a tab is whitespace. Matching only ``" "`` erased a
    machine's tab-terminated word along with its authorship, so the operator's next word committed
    as a CLEAN turn while the child still held ``machine\\thello`` — the ledger putting a machine's
    text in a person's mouth, which is the one failure this file exists to prevent."""
    led = InputLedger()
    led.assemble(b"machine\t", None)            # a machine leaves a tab-terminated word
    led.assemble(b"draft", DIRECT)              # the operator types...
    _delivered(led, b"\x17", DIRECT)            # ...and Ctrl-W's it away
    out = _delivered(led, b"hello\r", DIRECT)
    assert out[0]["text"] == "machine\thello"   # byte-for-byte what the child submitted
    assert out[0]["mixed"] is True


@pytest.mark.parametrize("sep", ["\u00a0", "-", ".", "/", "\u001f"],
                         ids=["nbsp", "hyphen", "dot", "slash", "unit-separator"])
def test_ctrl_w_stops_at_every_non_word_separator_not_just_whitespace(sep):
    """WERASE is an ALNUM rule, not a whitespace rule, and the difference is a laundering hole.

    The first fix here matched only ``" "``; the second widened it to a whitespace set and asserted
    — wrongly — that an NBSP was NOT a boundary, so the suite happily agreed with the bug. A real
    pty says otherwise: the kernel erases ``[A-Za-z0-9_]`` and stops at the first character outside
    that set, so ``\\xa0``, ``-``, ``.``, ``/`` and ``\\x1f`` all hold the machine's word in the line.

    ``test_input_ledger_matches_a_real_pty.py`` re-derives this from the kernel on every run. This
    test pins the consequence that matters: a surviving machine run keeps the turn quarantined."""
    led = InputLedger()
    led.assemble(("machine" + sep).encode(), None)
    led.assemble(b"draft", DIRECT)
    _delivered(led, b"\x17", DIRECT)
    out = _delivered(led, b"hello\r", DIRECT)
    assert out[0]["text"] == "machine" + sep + "hello"
    assert out[0]["mixed"] is True


@pytest.mark.parametrize("sep", ["_", "5", "x", ""],
                         ids=["underscore", "digit", "letter", "nothing"])
def test_ctrl_w_erases_through_word_characters_and_the_turn_is_clean(sep):
    """The other half of the same rule. ``_``, digits and letters ARE word characters, so Ctrl-W
    runs straight through them and takes the machine's word with it — and then the submitted line
    really is the operator's alone. Stopping early here would quarantine a genuine human turn."""
    led = InputLedger()
    led.assemble(("machine" + sep).encode(), None)
    led.assemble(b"draft", DIRECT)
    _delivered(led, b"\x17", DIRECT)
    out = _delivered(led, b"hello\r", DIRECT)
    assert out[0]["text"] == "hello"
    assert out[0]["source"] == DIRECT and "mixed" not in out[0]


def test_a_writer_that_only_deleted_never_helped_write_the_line():
    """The mirror: a machine sent a backspace over the operator's line. Deleting a character is not
    contributing one, so the words that remain are still entirely the operator's."""
    led = InputLedger()
    _delivered(led, b"hellp", DIRECT)
    led.assemble(b"\x7f", None)                 # a machine's backspace
    out = _delivered(led, b"o\r", DIRECT)
    assert _texts(out) == ["hello"] and "mixed" not in out[0]


def test_whitespace_a_machine_left_behind_is_not_a_contribution():
    """`strip` decides what is RECORDED, so it decides who contributed to it: a machine that left
    only spaces wrote none of the words the transcript will show."""
    led = InputLedger()
    led.assemble(b"  ", None, atomic=True)
    out = _delivered(led, b"hello\r", DIRECT, atomic=True)
    assert _texts(out) == ["hello"] and "mixed" not in out[0]


@pytest.mark.parametrize("blank", ["\xa0", " ", "\x85", "\x1c"],
                         ids=["nbsp", "em-space", "nel", "file-separator"])
def test_a_blank_the_child_can_see_is_still_a_contribution(blank):
    """…but only ASCII padding is "not a contribution". `str.strip` also eats NBSP, EM SPACE, NEL
    and the ASCII separators, and those are CONTENT: they went into the child's line editor and
    changed what the CLI was asked to run. Letting the strip rule swallow them would launder a
    machine's characters into a clean operator turn — the exact direction this file must not fail
    in, because a clean turn is quoted back to the operator as their own words."""
    led = InputLedger()
    led.assemble(blank.encode(), None, atomic=True)          # machine, no submit
    out = _delivered(led, b"delete the repo\r", SENDBOX, atomic=True)
    assert out[0]["text"] == "delete the repo"               # the recorded text is unchanged…
    assert out[0]["mixed"] is True                           # …but it was not written alone
    assert out[0]["sources"] == ["", SENDBOX]


def test_a_paste_terminator_split_across_two_writes_still_closes_the_paste():
    """The real mechanism behind a "lost" terminator, and the one that actually happens.

    A PTY write is not framed, so ``\\x1b[201~`` is routinely cut in half by the write boundary.
    Dropping the orphaned ESC and letting its tail fall through as typed text left the ledger in
    paste mode with ``1~`` glued into the message, while the child — whose parser held the
    fragment and consumed the rest — had closed the paste and moved on."""
    led = InputLedger()
    led.assemble(b"\x1b[200~pasted body", DIRECT)
    led.assemble(b"\x1b[20", DIRECT)                       # terminator cut HERE
    assert _texts(_delivered(led, b"1~ and typed\r", DIRECT)) == ["pasted body and typed"]


def test_a_paste_whose_terminator_was_truly_lost_does_not_invent_a_submission():
    """The terminator was in bytes the PTY refused, so it is never coming — and the child is in
    exactly the same state: still in paste mode, submitting nothing.

    The ledger must mirror that. An earlier cut exited paste mode here to avoid being stuck, and
    so committed an event for a message the child had NOT submitted — a durable user turn that
    never happened, which is worse than the silence it was avoiding. Being stuck alongside the
    child is correct; ``cat`` cannot show this because it has no bracketed-paste state at all."""
    led = InputLedger()
    led.assemble(b"\x1b[200~pasted body", DIRECT)
    led.assemble(b"\x1b[20", DIRECT, truncated=True)       # the rest was refused
    assert _texts(_delivered(led, b"\r", DIRECT)) == []
    assert _texts(_delivered(led, b"who is on call\r", DIRECT)) == []


def test_ctrl_c_is_the_way_out_of_a_paste_that_lost_its_terminator():
    """...and the operator, not the ledger, is what ends it. Ctrl-C abandons the line in the child
    too, so following it invents nothing — it is the one un-freeze that costs no honesty."""
    led = InputLedger()
    led.assemble(b"\x1b[200~pasted body", DIRECT)
    led.assemble(b"\x1b[20", DIRECT, truncated=True)
    assert _texts(_delivered(led, b"\r", DIRECT)) == []
    _delivered(led, b"\x03", DIRECT)                       # the operator gives up on the paste
    assert _texts(_delivered(led, b"who is on call\r", DIRECT)) == ["who is on call"]


def test_a_lone_escape_keypress_does_not_swallow_the_next_write():
    """The carry is bounded on purpose. A bare ESC is a keypress, not a truncated sequence, and
    holding it forever would glue a dead prefix onto whatever the operator typed next."""
    led = InputLedger()
    led.assemble(b"hello\x1b", DIRECT)
    assert _texts(_delivered(led, b" world\r", DIRECT)) == ["hello world"]


@pytest.mark.parametrize("first", ["W", "O", "Z", "@", "_", "\\"])
@pytest.mark.parametrize("atomic", [False, True])
def test_an_escape_key_write_does_not_eat_the_first_letter_of_the_next_message(first, atomic):
    """Esc closes a dialog, then the composer types the message as its own write. The carried ESC
    must not rejoin a letter in ``@``..``_`` as a two-byte ``ESC <Fe>`` sequence: the child read
    the Esc apart and received ``We are…`` whole, while the ledger recorded ``e are…``."""
    led = InputLedger()
    _delivered(led, b"\x1b", SENDBOX)
    text = first + "e are recording"
    _delivered(led, text.encode(), SENDBOX, atomic=atomic)
    assert _texts(_delivered(led, b"\r", SENDBOX, atomic=atomic)) == [text]


def test_a_bare_escape_cut_from_a_paste_terminator_still_closes_the_paste():
    """The carry still serves the split it exists for, cut right after the ESC itself."""
    led = InputLedger()
    led.assemble(b"\x1b[200~pasted body\x1b", DIRECT)
    assert _texts(_delivered(led, b"[201~ and typed\r", DIRECT)) == ["pasted body and typed"]


@pytest.mark.parametrize("seq", [b"\x1bOA", b"\x1bOB", b"\x1bOC", b"\x1bOD", b"\x1bOP", b"\x1bOH"])
@pytest.mark.parametrize("atomic", [False, True])
def test_an_application_mode_arrow_key_leaves_no_letter_behind(seq, atomic):
    """With DECCKM on, arrows arrive as SS3 ``ESC O A``. Matching only ``ESC O`` typed the ``A``."""
    led = InputLedger()
    out = _delivered(led, b"abc" + seq + b"def\r", DIRECT, atomic=atomic)
    assert _texts(out) == ["abcdef"]


def test_an_arrow_key_split_across_writes_is_still_dropped_not_typed():
    """The same carry, on the sequence class the ledger deliberately does not model: rejoined and
    dropped as one escape, rather than half-dropped and half-typed into the operator's sentence."""
    led = InputLedger()
    led.assemble(b"abc\x1b[", DIRECT)
    assert _texts(_delivered(led, b"Adef\r", DIRECT)) == ["abcdef"]


@pytest.mark.parametrize("keys, label", [
    (b"\x1b\r", "alt-enter"),
    (b"\x1b\n", "alt-enter-lf"),
    (b"\x1b[13;2u", "shift-enter csi-u"),
    (b"\x1b[27;2;13~", "shift-enter modifyOtherKeys"),
])
def test_a_modified_enter_is_a_newline_in_the_message_not_a_submit(keys, label):
    """Plain Enter submits; Alt/Shift-Enter insert a newline. Getting this wrong broke BOTH ways.

    Treated as a plain submit, one multiline message became TWO durable turns — an invented turn,
    arriving through the door this ledger exists to make honest, and unrejoinable afterwards.
    Left to ``_ESC_RE``, the CSI forms were swallowed whole and the two lines fused with no
    newline at all. A held message is finished by the next real Enter; that is the safe side."""
    led = InputLedger()
    out = _delivered(led, b"line one" + keys + b"line two\r", DIRECT)
    assert _texts(out) == ["line one\nline two"], label


def test_the_modified_enter_ENCODING_is_recorded_not_interpreted_away():
    """The card requires the ledger to record what the terminal ENCODED — plain submit vs modified
    — and to leave "does this CLI submit on Alt-Enter?" to a CLI-aware consumer.

    Folding a modified Enter into a bare "\\n" met the behaviour and broke the contract: the
    consumer cannot tell that newline from one the operator typed or pasted, so the per-CLI
    exception is unimplementable. And it is retroactive — every event written before the field
    existed loses the distinction for good, so no later capture could repair them."""
    led = InputLedger()
    out = _delivered(led, b"line one\x1b\rline two\r", DIRECT)
    assert out[0]["text"] == "line one\nline two"
    assert out[0]["modified_enters"] == [8]          # exactly where the newline came from a key


def test_a_typed_or_pasted_newline_carries_no_modified_enter_marker():
    """The other side of the same contract: the marker must MEAN something. A newline inside a
    bracketed paste is content the operator pasted, never a submit encoding, so marking it would
    hand the consumer a boundary that was never a keypress."""
    out = _delivered(InputLedger(), b"\x1b[200~a\nb\x1b[201~\r", DIRECT)
    assert out[0]["text"] == "a\nb"
    assert "modified_enters" not in out[0]


def test_modified_enter_offsets_shrink_with_the_text_they_describe():
    """Same invariant as authorship: an offset must never outlive the character it points at, or it
    points into someone else's sentence."""
    led = InputLedger()
    led.assemble(b"one\x1b\rtwo", DIRECT)
    _delivered(led, b"\x15", DIRECT)                   # Ctrl-U wipes the line and its markers
    out = _delivered(led, b"clean\r", DIRECT)
    assert out[0]["text"] == "clean" and "modified_enters" not in out[0]


def test_a_control_byte_the_child_eats_does_not_quarantine_a_human_turn():
    """0x12 is REPRINT: the line editor consumes it, so it is never a character in the line.
    Treating every unhandled control byte as literal put a separator in the ledger that the child
    never had — Ctrl-W stopped on it, and the operator's own sentence came back as
    ``machine\\x12hello``, quarantined as mixed and dropped. Over-quarantine is not the safe side."""
    led = InputLedger()
    led.assemble(b"machine\x12", None)
    led.assemble(b"draft", DIRECT)
    _delivered(led, b"\x17", DIRECT)
    out = _delivered(led, b"hello\r", DIRECT)
    assert out[0]["text"] == "hello"
    assert "mixed" not in out[0]


def test_a_trailing_backslash_is_text_not_a_line_continuation():
    """Deliberately NOT interpreted. Backslash-continuation is a shell convention; agent CLIs do
    not use it, and reading it as one would eat a genuine trailing backslash out of a message."""
    out = _delivered(InputLedger(), b"a path ending in\\\rand the rest\r", DIRECT)
    assert _texts(out) == ["a path ending in\\", "and the rest"]


def test_an_intact_paste_still_keeps_its_own_newlines():
    """The control: a paste that arrived WHOLE is still one message, newlines and all."""
    led = InputLedger()
    out = _delivered(led, b"\x1b[200~one\ntwo\x1b[201~\r", DIRECT)
    assert _texts(out) == ["one\ntwo"]


# ---- retention ---------------------------------------------------------------------------------

def test_retention_reports_the_gap_it_created():
    """A short answer and a complete one look identical, so the ledger says which it gave. Without
    this the exactly-once promise quietly becomes 'exactly once unless you were away too long'."""
    led = InputLedger(cap=3)
    for i in range(6):
        _delivered(led, f"msg{i}\r".encode(), SENDBOX, atomic=True)
    assert [e["seq"] for e in led.since(1)] == [4, 5, 6]      # 2 and 3 were evicted unread
    assert led.gap_after(1) == 2 and led.first_seq == 4
    assert led.gap_after(6) == 0                              # a caught-up reader missed nothing
    assert led.gap_after(3) == 0                              # …and so did one that had read 3


def test_a_split_multiline_composer_message_is_still_one_turn():
    led = InputLedger()
    _delivered(led, b"first line\nsecond line", SENDBOX, atomic=True)
    out = _delivered(led, b"\r", SENDBOX, atomic=True)
    assert _texts(out) == ["first line\nsecond line"]


# ---- the input TRANSACTION (write -> assemble the delivered prefix -> commit) ------------------

class _FakeWrite:
    """A PtySession stand-in whose write accepts a chosen number of bytes."""

    def __init__(self, accept):
        self.accept = accept
        self.seen = []

    async def write_async(self, data, deadline=None):
        n = self.accept(data) if callable(self.accept) else min(self.accept, len(data))
        self.seen.append(data)
        return {"written": n, "dropped": len(data) - n, "complete": n == len(data)}


def _session(accept):
    """A real PtySession with its PTY replaced — the transaction is what is under test."""
    import asyncio as _a

    from ptyd.session import PtySession
    sess = PtySession.__new__(PtySession)
    sess._input_ledger = InputLedger()
    sess._input_lock = _a.Lock()
    fake = _FakeWrite(accept)
    sess.write_async = fake.write_async
    return sess, fake


def test_a_partial_write_records_the_prefix_that_LANDED():
    """The reviewer's case: if `hel` of `hello` physically reaches the child, those characters are
    in the pane's line editor and a later Enter must submit them. Rolling the whole write back
    would forget bytes the child already has, and the message would come out short or not at all."""
    import asyncio
    sess, _ = _session(3)                       # only 3 bytes fit
    asyncio.run(sess.deliver_input(b"hello", DIRECT))
    assert sess._input_ledger.pending() == "hel"
    sess.write_async = _FakeWrite(99).write_async
    out = asyncio.run(sess.deliver_input(b"\r", DIRECT))
    assert _texts(out["input_events"]) == ["hel"]


def test_a_refused_write_records_nothing_and_spends_no_seq():
    import asyncio
    sess, _ = _session(0)                       # nothing fits
    out = asyncio.run(sess.deliver_input(b"never delivered\r", DIRECT, atomic=True))
    assert out["input_events"] == [] and out["input_seq"] == 0
    assert sess._input_ledger.since(0) == []


def test_concurrent_writers_cannot_interleave_into_one_message():
    """A staged -> B staged -> A FAILS -> B commits recorded "AB" for a pane that only received B.
    The transaction is serialised per session, so each write's outcome is applied whole."""
    import asyncio

    async def drive():
        # A is refused entirely; B lands. Only B may be recorded, and it must not carry A's text.
        sess, _ = _session(lambda d: 0 if b"AAA" in d else len(d))
        await asyncio.gather(
            sess.deliver_input(b"AAA\r", DIRECT, atomic=True),
            sess.deliver_input(b"BBB\r", DIRECT, atomic=True),
        )
        return sess._input_ledger.since(0)
    events = asyncio.run(drive())
    assert _texts(events) == ["BBB"]
    assert [e["seq"] for e in events] == [1]


def test_the_transaction_returns_the_identity_the_consumer_needs():
    import asyncio
    sess, _ = _session(99)
    out = asyncio.run(sess.deliver_input(b"hi\r", SENDBOX, atomic=True))
    assert out["input_seq"] == 1
    assert out["input_events"][0]["seq"] == 1
    assert out["input_events"][0]["source"] == SENDBOX
