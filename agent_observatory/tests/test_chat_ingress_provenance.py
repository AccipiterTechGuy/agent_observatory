"""The human-turn INGRESS CONTRACT: two doors, one turn each, provenance kept.

Supersedes the "SINGLE-SOURCE user turns" rule of 2026-07-23 (``ddb5749``), which recorded a
turn only when it came through the obs send box and dropped every parser-discovered user block.
That rule ended the CLI-echo bug class by deleting the data, and the bill arrived as
``tests/fixtures/chat/evidence_chat_20260802_153730_08eca863.md``: a live codex talk archived
with BOTH of its opening prompts missing, and — because the assistant turn position is counted
from stored user turns and collapses to ``-1`` without them, disarming every position-anchored
store module — its one streamed reply archived as TEN growing prefix sections.

The two failures are ONE failure, and this file pins the whole lifecycle that replaces it:

  * ``observatory_sendbox`` — recorded synchronously by ``POST /api/pane/{addr}/send``, only
    once the PTY layer confirms delivery;
  * ``direct_terminal``    — discovered by the archive sweep and reconciled against the stored
    turn sequence BY POSITION, so an echo aligns and only genuinely new input is written;
  * provenance on every stored user turn, in the heading, leaving the visible text untouched;
  * one logical assistant reply, one section.

Screens here are hand-made marker streams where the point is the STORE's behaviour, and real
per-CLI screens through the real parsers where the point is the whole pipeline
(``test_ingress_simulator.py`` drives that for all nine runtimes).
"""
from __future__ import annotations

import importlib
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from observatory import config

ingress = importlib.import_module("chat_history.ingress")
store = importlib.import_module("chat_history.store")
timekeeper = importlib.import_module("chat_history.timekeeper")

_T0 = datetime(2026, 8, 2, 15, 37, 30, tzinfo=timezone(timedelta(hours=3)))
_EVIDENCE = Path(__file__).parent / "fixtures" / "chat" / \
    "evidence_chat_20260802_153730_08eca863.md"

# The recorded chat log this replays is not shipped in the public tree.
_needs_evidence = pytest.mark.skipif(not _EVIDENCE.exists(),
                                     reason="the recorded chat log is not shipped")


def _t(secs):
    return _T0 + timedelta(seconds=secs)


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    # ARM the direct-terminal door: it ships disarmed per CLI
    # (chat_history.ingress.direct_armed); these tests exercise the mechanism.
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("*",))
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


def _pane(pane_id="f2848bd4a092", runtime="codex"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 90210, "process_start_time": 1.0,
            "runtime": runtime, "command": runtime, "cwd": "/tmp/ws"}


def _turns(pane):
    rec = store.read_chat(store.lookup_chat_id(pane))
    return (rec or {}).get("turns_detail", [])


def _sweep(pane, lines, *, source="codex", now=None, times=2):
    """The archive sweep, run the way a LIVE pane gets it — the same screen more than once.

    The store holds a terminal-side candidate until it SURVIVES a re-render
    (``store._DIRECT_CONFIRM_SWEEPS``), because a mid-repaint tear is a one-frame artifact and a
    submitted prompt is not. A one-shot sweep models a cadence no pane has ever had, so these
    tests use the real one and report the two sweeps' totals."""
    total = {"users": 0, "appended": 0}
    for _ in range(times):
        r = store.sync_messages(pane, lines, source=source, now=now)
        total = {**r, "users": total["users"] + r.get("users", 0),
                 "appended": total["appended"] + r.get("appended", 0)}
    return total


def _users(pane):
    return [(t["text"], t["source"]) for t in _turns(pane) if t["role"] == "user"]


def _asst(pane):
    return [t["text"] for t in _turns(pane) if t["role"] == "assistant"]


# ── THE EVIDENCE REPLAY ──────────────────────────────────────────────────────

def _evidence_parts():
    """(greeting, [10 growth frames]) — verbatim from the live evidence file."""
    turns = store._split_turns(_EVIDENCE.read_text(encoding="utf-8"))
    return turns[0]["text"], [t["text"] for t in turns[1:11]]


@_needs_evidence
def test_the_evidence_file_still_shows_the_defect_it_was_captured_for():
    """The fixture is only evidence while it still holds the failure: ten assistant sections
    that are each a strict prefix of the next (one reply), and not one user section for the two
    prompts that produced them. If a future edit sanitises the file, this fails FIRST — the
    replay below would otherwise start proving nothing."""
    turns = store._split_turns(_EVIDENCE.read_text(encoding="utf-8"))
    story = [t["text"] for t in turns[1:11]]
    assert all(t["role"] == "assistant" for t in turns[:11])
    assert all(story[i + 1].startswith(story[i]) and story[i + 1] != story[i]
               for i in range(len(story) - 1))
    assert len(story[0]) == 893 and len(story[-1]) == 11224
    first_users = [t["text"] for t in turns if t["role"] == "user"][:1]
    assert "hi" not in first_users and "just testing tell a long story" not in first_users


@_needs_evidence
def test_evidence_replays_to_two_user_turns_and_two_assistant_turns(chatdir):
    """THE CARD'S REGRESSION PROBE. The same ten growth frames, swept the same way, with the two
    prompts typed straight into the terminal exactly as they were live.

    Expected logical transcript: two user turns, two assistant turns, the long story present
    ONCE, zero partial-prefix duplicates."""
    greeting, frames = _evidence_parts()
    p = _pane()
    _sweep(p, ["❯ user", "hi", "", "● assistant", greeting, ""],
                        source="codex", now=_t(0))
    for i, frame in enumerate(frames):
        _sweep(p, ["❯ user", "hi", "", "● assistant", greeting, "",
                                "❯ user", "just testing tell a long story", "",
                                "● assistant", *frame.split("\n"), ""],
                            source="codex", now=_t(17 + i * 8))

    assert _users(p) == [("hi", ingress.DIRECT),
                         ("just testing tell a long story", ingress.DIRECT)]
    bodies = _asst(p)
    assert bodies == [greeting, frames[-1]]
    assert sum(1 for b in bodies if b == frames[-1]) == 1        # the story, exactly once
    assert not any(bodies[i + 1].startswith(bodies[i]) for i in range(len(bodies) - 1))


@_needs_evidence
def test_evidence_replay_is_idempotent_and_survives_a_restart(chatdir):
    """Re-sweeping the final screen — and re-sweeping it again after the derived cache is wiped,
    as an observatory restart does — adds nothing of either role."""
    greeting, frames = _evidence_parts()
    p = _pane()
    final = ["❯ user", "hi", "", "● assistant", greeting, "",
             "❯ user", "just testing tell a long story", "",
             "● assistant", *frames[-1].split("\n"), ""]
    _sweep(p, final, source="codex", now=_t(0))
    before = Path(store._find_chat_file(store.lookup_chat_id(p))).read_text(encoding="utf-8")
    _sweep(p, final, source="codex", now=_t(9))
    store._DEDUP_CACHE.clear()                                   # obs restart
    _sweep(p, final, source="codex", now=_t(18))
    after = Path(store._find_chat_file(store.lookup_chat_id(p))).read_text(encoding="utf-8")
    assert before == after


# ── WHY THE TWO SYMPTOMS ARE ONE DEFECT ──────────────────────────────────────

def test_a_chat_with_no_user_turns_still_stores_its_reply_once(chatdir):
    """The defect's engine, isolated: with nothing to count positions from, the first assistant
    block used to be handed ``turn_pos=-1`` — which every position-anchored store module reads as
    "no position known" (they gate on ``turn_pos >= 0``) — so replace-on-grow never armed and each
    growth frame appended. A chat that never receives a user turn must still store its reply once."""
    p = _pane()
    for n in (20, 60, 140, 300):
        _sweep(p, ["● assistant", "A" * n, ""], source="codex", now=_t(n))
    assert _users(p) == []
    assert _asst(p) == ["A" * 300]


def test_turn_pos_is_zero_not_minus_one_for_the_first_block(chatdir):
    """The mechanism itself, so a future refactor cannot re-introduce the -1 by accident."""
    p = _pane()
    seen = []
    real = store.append_assistant_message

    def spy(pane, text, **kw):
        seen.append(kw.get("turn_pos"))
        return real(pane, text, **kw)

    store.append_assistant_message = spy
    try:
        store.sync_messages(p, ["● assistant", "first reply", ""],
                            source="codex", now=_t(0))
    finally:
        store.append_assistant_message = real
    assert seen == [0]


# ── DOOR 1: the Observatory send box ─────────────────────────────────────────

def test_sendbox_turn_is_recorded_once_with_its_provenance(chatdir):
    p = _pane()
    store.append_user_message(p, "run the tests", now=_t(0), source=ingress.SENDBOX)
    assert _users(p) == [("run the tests", ingress.SENDBOX)]
    text = Path(store._find_chat_file(store.lookup_chat_id(p))).read_text(encoding="utf-8")
    assert "- user [observatory_sendbox]" in text
    assert "\nrun the tests\n" in text          # the visible text is untouched by the marker


def test_the_terminal_echo_of_a_sendbox_turn_reconciles_instead_of_duplicating(chatdir):
    p = _pane()
    store.append_user_message(p, "run the tests", now=_t(0), source=ingress.SENDBOX)
    for i in range(1, 6):                        # the echo sits on screen for many sweeps
        _sweep(p, ["❯ user", "run the tests", "", "● assistant", "Running.", ""],
                            source="codex", now=_t(i))
    assert _users(p) == [("run the tests", ingress.SENDBOX)]
    assert _asst(p) == ["Running."]


def test_a_wrapped_multiline_echo_still_reconciles(chatdir):
    """The send box stores the EXACT submitted text; the CLI re-flows it to the pane width and
    the parser hands the sweep those wrapped rows. Byte-equality is therefore the exception for
    anything longer than a pane is wide — the pairing folds whitespace so position identity
    survives the re-wrap."""
    sent = "please refactor the parser and then run the full suite twice"
    p = _pane()
    store.append_user_message(p, sent, now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "please refactor the parser and then",
                            "run the full suite twice", "", "● assistant", "On it.", ""],
                        source="codex", now=_t(1))
    assert _users(p) == [(sent, ingress.SENDBOX)]


def test_a_multiline_send_reconciles_with_its_echo(chatdir):
    sent = "line one\nline two\nline three"
    p = _pane()
    store.append_user_message(p, sent, now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "line one", "line two", "line three", "",
                            "● assistant", "Got it.", ""], source="codex", now=_t(1))
    assert _users(p) == [(sent, ingress.SENDBOX)]


def test_rapid_back_to_back_sends_each_keep_their_own_turn(chatdir):
    p = _pane()
    for i in range(4):
        store.append_user_message(p, "go", now=_t(i), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "go", "", "❯ user", "go", "", "❯ user", "go", "",
                            "❯ user", "go", "", "● assistant", "Done four times.", ""],
                        source="codex", now=_t(9))
    assert _users(p) == [("go", ingress.SENDBOX)] * 4


# ── DOOR 2: the pane's own terminal ──────────────────────────────────────────

def test_a_terminal_typed_turn_is_recorded_once_with_its_provenance(chatdir):
    p = _pane()
    for i in range(6):                           # the same screen, swept over and over
        _sweep(p, ["❯ user", "typed straight in", "",
                                "● assistant", "Understood.", ""], source="codex", now=_t(i))
    assert _users(p) == [("typed straight in", ingress.DIRECT)]
    assert _asst(p) == ["Understood."]


def test_the_same_text_sent_twice_stays_two_turns_through_the_box(chatdir):
    """Identity is the SEND — a property no content hash can express, and the send box has it:
    each POST is a turn, so the same sentence submitted twice is two sections."""
    p = _pane()
    store.append_user_message(p, "continue", now=_t(0), source=ingress.SENDBOX)
    store.append_user_message(p, "continue", now=_t(5), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "continue", "", "● assistant", "ok", "",
               "❯ user", "continue", "", "● assistant", "ok again", ""],
           source="codex", now=_t(9))
    assert _users(p) == [("continue", ingress.SENDBOX)] * 2
    markers = store.conversation_markers(store.lookup_chat_id(p))
    assert markers.count(store._MARK_USER) == 2      # …and the view shows both


def test_the_same_text_typed_twice_stays_two_turns(chatdir):
    """The card's rule, through the TERMINAL door: identity is the turn's POSITION, never its
    text. Two real sends of the same sentence sit at two positions, so both are archived — a
    hash-based identity cannot express this, which is exactly why the store does not use one."""
    p = _pane()
    _sweep(p, ["❯ user", "continue", "", "● assistant", "ok", ""], source="codex", now=_t(0))
    _sweep(p, ["❯ user", "continue", "", "● assistant", "ok", "",
               "❯ user", "continue", "", "● assistant", "ok again", ""],
           source="codex", now=_t(5))
    assert _users(p) == [("continue", ingress.DIRECT)] * 2
    assert _asst(p) == ["ok", "ok again"]            # …and both replies, in order
    markers = store.conversation_markers(store.lookup_chat_id(p))
    assert markers.count(store._MARK_USER) == 2      # the view shows both


def test_repeats_survive_a_restart_and_a_re_sweep(chatdir):
    """The pair must still be TWO after the derived state is rebuilt from the .md, and a later
    sweep of the same screen must not add a third."""
    p = _pane()
    screen = ["❯ user", "continue", "", "● assistant", "ok", "",
              "❯ user", "continue", "", "● assistant", "ok again", ""]
    _sweep(p, screen, source="codex", now=_t(0))
    _sweep(p, screen, source="codex", now=_t(5))
    store._DEDUP_CACHE.clear()                        # obs restart
    out = _sweep(p, screen, source="codex", now=_t(9))
    assert out["users"] == 0
    assert _users(p) == [("continue", ingress.DIRECT)] * 2


def test_a_mixed_chat_keeps_each_turn_on_its_own_door(chatdir):
    p = _pane()
    store.append_user_message(p, "from the box", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "from the box", "", "● assistant", "one", "",
                            "❯ user", "typed in the pane", "", "● assistant", "two", ""],
                        source="codex", now=_t(5))
    assert _users(p) == [("from the box", ingress.SENDBOX),
                         ("typed in the pane", ingress.DIRECT)]
    assert [t["role"] for t in _turns(p)] == ["user", "assistant", "user", "assistant"]


def test_a_half_rendered_turn_and_its_completion_are_one_turn(chatdir):
    p = _pane()
    _sweep(p, ["❯ user", "and then rest", "", "● assistant", "ok", ""],
                        source="codex", now=_t(0))
    _sweep(p, ["❯ user", "and then restart the service", "",
                            "● assistant", "ok", ""], source="codex", now=_t(1))
    shown = [ln for ln in store.conversation_markers(store.lookup_chat_id(p))
             if ln and ln != store._MARK_ASST]
    assert shown.count("and then restart the service") == 1
    assert "and then rest" not in shown           # the fragment is folded, not shown beside it


def test_a_scrolled_window_re_appends_nothing(chatdir):
    p = _pane()
    _sweep(p, ["❯ user", "first", "", "● assistant", "one", "",
                            "❯ user", "second", "", "● assistant", "two", ""],
                        source="codex", now=_t(0))
    out = _sweep(p, ["❯ user", "second", "", "● assistant", "two", ""],
                              source="codex", now=_t(5))
    assert out["users"] == 0 and out["appended"] == 0
    assert [t for t, _s in _users(p)] == ["first", "second"]


def test_a_stale_screen_snapshot_re_appends_nothing(chatdir):
    """A capture taken BEFORE the newest turn (a repaint TUI re-printing from the top, or a
    delayed poll) shows a PREFIX of what the store holds. Nothing visible is new."""
    p = _pane()
    _sweep(p, ["❯ user", "first", "", "● assistant", "one", "",
                            "❯ user", "second", "", "● assistant", "two", ""],
                        source="codex", now=_t(0))
    out = _sweep(p, ["❯ user", "first", "", "● assistant", "one", ""],
                              source="codex", now=_t(5))
    assert out["users"] == 0
    assert [t for t, _s in _users(p)] == ["first", "second"]


def test_a_repeated_send_does_not_create_a_false_anchor(chatdir):
    """A CLI that keys its repaint windows by prompt TEXT (antigravity, live) collapses a
    re-sent message, so the sweep sees a SUBSEQUENCE, not a suffix: stored [a, b, a] against a
    visible [a, b]. Matching the trailing stored ``a`` to the window's leading ``a`` gave an
    anchor of 1 and re-appended ``b`` — a duplicate of a turn already held (caught by
    scripts/simulate_ingress_both_sides.py). The head reading wins the tie."""
    p = _pane()
    store.append_user_message(p, "again", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "again", "", "● assistant", "one", "",
                            "❯ user", "middle", "", "● assistant", "two", ""],
                        source="codex", now=_t(1))
    store.append_user_message(p, "again", now=_t(2), source=ingress.SENDBOX)
    out = _sweep(p, ["❯ user", "again", "", "● assistant", "one", "",
                                  "❯ user", "middle", "", "● assistant", "two", ""],
                              source="codex", now=_t(3))
    assert out["users"] == 0
    assert [t for t, _s in _users(p)] == ["again", "middle", "again"]


def test_pane_reuse_starts_a_clean_chat(chatdir):
    """A recycled pane ADDRESS with a new process is a new identity — it must not inherit the
    previous session's turns, and its own first turn must not reconcile against them."""
    first = _pane()
    store.append_user_message(first, "old session", now=_t(0), source=ingress.SENDBOX)
    second = {**_pane(), "pid": 90211, "process_start_time": 2.0}
    _sweep(second, ["❯ user", "old session", "", "● assistant", "fresh", ""],
                        source="codex", now=_t(5))
    assert store.lookup_chat_id(first) != store.lookup_chat_id(second)
    assert _users(second) == [("old session", ingress.DIRECT)]
    assert _users(first) == [("old session", ingress.SENDBOX)]


def test_concurrent_panes_do_not_cross_contaminate(chatdir):
    a = _pane("paneAAAA0001")
    b = _pane("paneBBBB0002")
    store.append_user_message(a, "alpha", now=_t(0), source=ingress.SENDBOX)
    store.append_user_message(b, "beta", now=_t(0), source=ingress.SENDBOX)
    _sweep(a, ["❯ user", "alpha", "", "● assistant", "reply A", "",
                            "❯ user", "typed A", "", "● assistant", "reply A2", ""],
                        source="codex", now=_t(1))
    _sweep(b, ["❯ user", "beta", "", "● assistant", "reply B", "",
                            "❯ user", "typed B", "", "● assistant", "reply B2", ""],
                        source="codex", now=_t(1))
    assert _users(a) == [("alpha", ingress.SENDBOX), ("typed A", ingress.DIRECT)]
    assert _users(b) == [("beta", ingress.SENDBOX), ("typed B", ingress.DIRECT)]
    assert _asst(a) == ["reply A", "reply A2"] and _asst(b) == ["reply B", "reply B2"]


def test_state_reseeds_from_the_file_after_a_restart(chatdir):
    """Derived state is rebuilt from the .md — including each turn's provenance, so a
    post-restart sweep re-anchors instead of re-appending."""
    p = _pane()
    store.append_user_message(p, "before restart", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "before restart", "", "● assistant", "ok", "",
                            "❯ user", "typed too", "", "● assistant", "sure", ""],
                        source="codex", now=_t(1))
    store._DEDUP_CACHE.clear()                                  # obs restart
    out = _sweep(p, ["❯ user", "before restart", "", "● assistant", "ok", "",
                                  "❯ user", "typed too", "", "● assistant", "sure", ""],
                              source="codex", now=_t(9))
    assert (out["users"], out["appended"]) == (0, 0)
    assert _users(p) == [("before restart", ingress.SENDBOX), ("typed too", ingress.DIRECT)]


# ── THE HUMAN-TURN GATE ──────────────────────────────────────────────────────

@pytest.mark.parametrize("body", [
    "╭──────────────────────────────╮",
    "│ > still being typed          │",
    "──────────────────────────────────────",
    "❯",
    "[tool: Bash(ls -la)]",
    "⎿  Read 40 lines",
    "✻ Crunched for 12s",
    "diff --git a/x.py b/x.py",
    "@@ -1,3 +1,4 @@",
    "  12 +    print(name)",
    "$ git status",
])
def test_furniture_is_never_a_human_turn(body):
    assert ingress.is_human_turn(body) is False


@pytest.mark.parametrize("body", [
    "hi",
    "> a quoted line the operator actually typed\nand a real sentence under it",
    "please apply this:\ndiff --git a/x.py b/x.py\n@@ -1,3 +1,4 @@",
    "The ╭ character opens a box.",
    "no",
])
def test_a_real_message_is_never_dropped(body):
    assert ingress.is_human_turn(body) is True


def test_per_cli_furniture_is_scoped_to_its_own_cli():
    """codex's ``›`` placeholder is furniture FOR CODEX; the same row must not be judged for a
    CLI that does not draw it, so one runtime's rule can never eat another's turn."""
    assert ingress.is_human_turn("› Summarize recent commits", runtime="codex") is False
    assert ingress.is_human_turn("› Summarize recent commits", runtime="claude") is True


def test_an_unsent_composer_draft_is_never_stored(chatdir):
    """A draft that leaks past a parser must not become a turn — and if a CLI's box row does get
    marked as user text, the gate refuses it rather than attributing words to the operator."""
    p = _pane()
    out = _sweep(p, ["❯ user", "│ > push to main also", "",
                                  "● assistant", "Standing by.", ""],
                              source="codex", now=_t(0))
    assert out["users"] == 0
    assert _users(p) == []
    assert _asst(p) == ["Standing by."]


def test_the_direct_terminal_door_is_armed_per_cli_by_evidence(tmp_path, monkeypatch):
    """The SHIPPED default, pinned deliberately: a kind is armed only when its OWN live corpus
    replays clean (``tests/fixtures/cli_corpus/`` + ``test_cli_corpus_replay``), the same
    one-CLI-one-row-its-own-evidence discipline as the ``STORES`` rows.

    codex is the case that proves the list means something: its build never paints the submitted
    prompt — 65 captures, zero user blocks AND zero tears — so there is nothing to ingest from
    the screen and it stays OFF, however clean the mechanism is."""
    from observatory import config
    armed = set(config.CHAT_HISTORY_DIRECT_TERMINAL_KINDS)
    corpora = {p.name.split(".")[0]
               for p in (Path(__file__).parent / "fixtures" / "cli_corpus").glob("*.json.gz")}
    assert armed, "the door ships armed for nobody — did an arming decision get reverted?"
    assert armed <= corpora, (
        f"armed without a committed corpus to justify it: {sorted(armed - corpora)}")
    assert "codex" not in armed          # never paints the prompt — see the docstring
    for kind in armed:
        assert ingress.direct_armed(kind) is True
    for kind in ("wavefront", "future-cli", ""):
        assert ingress.direct_armed(kind) is False


def test_an_unarmed_kind_records_no_terminal_turn(chatdir, monkeypatch):
    """With a kind off the list the sweep stores no terminal turn at all — the pre-card
    behaviour, which is a known loss but never a fabrication. The reply still lands."""
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("kimi",))
    p = _pane()
    for _ in range(3):
        store.sync_messages(p, ["❯ user", "typed straight in", "",
                                "● assistant", "Understood.", ""], source="codex", now=_t(0))
    assert _users(p) == []
    assert _asst(p) == ["Understood."]


def test_arming_one_cli_does_not_arm_another(chatdir, monkeypatch):
    """One CLI, one row — the arming list is per kind, never a blanket flip."""
    from observatory import config
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("kimi",))
    assert ingress.direct_armed("kimi") is True
    assert ingress.direct_armed("codex") is False
    p = _pane()
    for _ in range(3):
        store.sync_messages(p, ["❯ user", "typed", "", "● assistant", "ok", ""],
                            source="codex", now=_t(0))
    assert _users(p) == []


def test_normalize_never_invents_a_third_source():
    assert ingress.normalize("observatory_sendbox") == ingress.SENDBOX
    assert ingress.normalize("direct_terminal") == ingress.DIRECT
    for junk in (None, "", "pty", "capture", True, 17, "OBSERVATORY_SENDBOX "):
        assert ingress.normalize(junk) in ingress.SOURCES
    assert ingress.normalize("OBSERVATORY_SENDBOX ") == ingress.SENDBOX   # case/space tolerant


# ── PROVENANCE IN THE DURABLE FILE + THE READ API ────────────────────────────

def test_provenance_round_trips_through_the_file(chatdir):
    p = _pane()
    store.append_user_message(p, "one", now=_t(0), source=ingress.SENDBOX)
    store.append_user_message(p, "two", now=_t(1), source=ingress.DIRECT)
    assert _users(p) == [("one", ingress.SENDBOX), ("two", ingress.DIRECT)]


def test_a_legacy_heading_without_provenance_reads_as_unknown(chatdir):
    """Every chat written before this card has bare ``- user`` headings. They must still parse,
    and must report UNKNOWN rather than being guessed into one of the two real doors."""
    p = _pane()
    store.append_user_message(p, "seed", now=_t(0), source=ingress.SENDBOX)
    path = Path(store._find_chat_file(store.lookup_chat_id(p)))
    path.write_text(path.read_text(encoding="utf-8")
                    .replace(" - user [observatory_sendbox]", " - user"), encoding="utf-8")
    store._DEDUP_CACHE.clear()
    assert _users(p) == [("seed", ingress.UNKNOWN)]


def test_conversation_markers_carry_provenance_beside_an_unchanged_stream(chatdir):
    p = _pane()
    store.append_user_message(p, "from the box", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "from the box", "", "● assistant", "one", "",
                            "❯ user", "typed here", "", "● assistant", "two", ""],
                        source="codex", now=_t(1))
    cid = store.lookup_chat_id(p)
    lines, turns = store.conversation_markers_with_turns(cid)
    assert lines == store.conversation_markers(cid)          # the text stream is untouched
    assert [(t["role"], t.get("source")) for t in turns] == [
        ("user", ingress.SENDBOX), ("assistant", None),
        ("user", ingress.DIRECT), ("assistant", None),
    ]


def test_every_reader_of_the_heading_format_agrees_with_the_writer(chatdir):
    """The heading format has MIRRORS outside the store — a byte-level scanner behind the
    Closed-Sessions 💬 badge and two proof harnesses — and each one silently under-reports when
    it drifts (the badge counted a stamped user turn as no turn at all). Every mirror is checked
    against a heading the store ACTUALLY wrote, so drift fails here instead of in production."""
    import re

    import closed_session_history as csh

    p = _pane()
    store.append_user_message(p, "one", now=_t(0), source=ingress.SENDBOX)
    store.append_user_message(p, "two", now=_t(1), source=ingress.DIRECT)
    _sweep(p, ["● assistant", "a reply", ""], source="codex", now=_t(2))
    path = Path(store._find_chat_file(store.lookup_chat_id(p)))
    text = path.read_text(encoding="utf-8")
    headings = [ln for ln in text.splitlines() if ln.startswith("## ")]
    assert len(headings) == 3

    # the store's own parser
    assert all(store._SECTION_RE.match(h) for h in headings)
    # the Closed-Sessions badge scanner (bytes)
    assert len(csh._CHAT_SECTION_BYTES_RE.findall(text.encode("utf-8"))) == 3
    # the two proof harnesses
    for script, attr in (("validate_pane_streams.py", "_SECTION_RE"),
                         ("chat_history_harness.py", "_BLOCK")):
        src = (Path(__file__).parents[1] / "scripts" / script).read_text(encoding="utf-8")
        pattern = re.search(rf"^{attr} = re\.compile\(\s*\n?(.*?)\)\n", src, re.M | re.S)
        assert pattern, f"{script}: {attr} not found — did it move?"
        assert "[a-z][a-z0-9_]*(?:\\#\\d+)?" in pattern.group(1), (
            f"{script}: {attr} does not accept the ingress provenance marker WITH its ptyd "
            f"input_seq — a mirror that stops at the source name silently skips every turn "
            f"stamped with a sequence number")


def test_read_chat_exposes_provenance_for_the_history_api(chatdir):
    """``GET /api/chat_history/{chat_id}`` serves ``read_chat`` verbatim, so this IS the API's
    provenance contract."""
    p = _pane()
    store.append_user_message(p, "asked via the box", now=_t(0), source=ingress.SENDBOX)
    rec = store.read_chat(store.lookup_chat_id(p))
    assert [t.get("source") for t in rec["turns_detail"]] == [ingress.SENDBOX]


# ── THE SEND ROUTE ITSELF ────────────────────────────────────────────────────

def _drive_send(monkeypatch, result, text="hello"):
    """Call the REAL ``POST /api/pane/{addr}/send`` handler with only the PTY write replaced.

    ``result`` is what ptyd reported. A DELIVERED human submission carries an ``input_events``
    entry — that event, not ``ok``, is what authorises a durable turn."""
    import asyncio

    from observatory import actions
    monkeypatch.setattr(actions, "send_to_pane_by_id",
                        lambda pid, **kw: dict(result), raising=False)
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pid))
    from api.pane_actions import api_pane_send
    return asyncio.run(api_pane_send("f2848bd4a092",
                                     {"pane_id": "f2848bd4a092", "text": text, "enter": True}))


def test_a_delivered_send_is_recorded_at_its_ingress(chatdir, monkeypatch):
    resp = _drive_send(monkeypatch, {
        "ok": True, "sent": True, "session_started_at": 1718524530.0,
        "input_events": [{"seq": 7, "source": ingress.SENDBOX, "at": 1718524531.0,
                          "text": "delivered text"}]}, text="delivered text")
    assert resp.status_code == 200
    assert _users(_pane()) == [("delivered text", ingress.SENDBOX)]
    turn = [t for t in _turns(_pane()) if t["role"] == "user"][0]
    assert turn["input_seq"] == 7                 # ptyd's own sequence, end to end
    assert turn["when"] == timekeeper.now_local_label(
        # committed ledger time, not route return time (a real epoch: Windows' localtime()
        # rejects one as tiny as 1.0)
        datetime.fromtimestamp(1718524531.0).astimezone())
    rec = store.read_chat(store.lookup_chat_id(_pane()))
    assert rec["session_started_at"] == "1718524530.0"   # the session INSTANCE those seqs belong to


@pytest.mark.parametrize("bad_at", [None, "not-a-time", {}, 1e20, -1e20])
def test_send_route_bad_submit_time_keeps_current_time_fallback(chatdir, monkeypatch, bad_at):
    """Unusable submit clocks never raise into the send route and never drop the turn.

    The out-of-range epochs raise ``OverflowError`` in ``fromtimestamp``, not the
    malformed-value errors; they must take the same write-time fallback as a missing
    ``at``. (The bare-``Infinity`` sibling is pinned on the consumer path in
    test_ledger_consumer — here the route echoes ptyd's result verbatim, and FastAPI's
    strict ``allow_nan=False`` JSON encoding refuses a non-finite float in that echo.)
    """
    captured = []

    def _append(*args, **kwargs):
        captured.append(kwargs.get("now"))
        return {"ok": True, "appended": True}

    monkeypatch.setattr(store, "append_user_message", _append)
    resp = _drive_send(monkeypatch, {
        "ok": True, "sent": True, "session_started_at": 1718524530.0,
        "input_events": [{"seq": 7, "source": ingress.SENDBOX, "at": bad_at,
                          "text": "delivered text"}]}, text="delivered text")
    assert resp.status_code == 200
    assert captured == [None]


def test_a_send_with_no_committed_event_records_nothing(chatdir, monkeypatch):
    """THE unsubmitted-draft class, closed at the API. `enter=False` puts text in the box and
    submits nothing, so ptyd commits no event — and without an event there is no turn, however
    cheerfully the write reports ok/sent. Gating on ok/sent alone stored the draft."""
    resp = _drive_send(monkeypatch, {"ok": True, "sent": True, "input_events": []},
                       text="UNSUBMITTED_DRAFT")
    assert resp.status_code == 200
    assert store.lookup_chat_id(_pane()) is None or _users(_pane()) == []


def test_a_partly_delivered_write_still_records_what_was_submitted(chatdir, monkeypatch):
    """The mirror case: ptyd reports ok=False because bytes were dropped, but an EARLIER line in
    the same write did submit. The event is the authority, so that line is recorded."""
    _drive_send(monkeypatch, {
        "ok": False, "sent": False,
        "input_events": [{"seq": 1, "source": ingress.SENDBOX, "at": 1.0, "text": "landed"}]},
        text="landed\rdropped")
    assert _users(_pane()) == [("landed", ingress.SENDBOX)]


def test_the_ptyd_adapter_carries_the_sequence_to_the_durable_heading(chatdir, monkeypatch):
    """ADAPTER-TO-ROUTE, not two isolated ends. A fake ptyd HTTP response carrying seq 7 must come
    out the other side as `#7` in the durable heading — the adapter reduced the response to
    ok/written/dropped and silently dropped the identity, which no test at either end could see."""
    import asyncio

    from observatory import actions, ptyd_client

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"ok": True, "written": 5, "dropped": 0, "input_seq": 7,
                    "session_started_at": 1718524530.0,
                    "input_events": [{"seq": 7, "source": ingress.SENDBOX, "at": 1.0,
                                      "text": "hello"}]}

    class _Client:
        @staticmethod
        def post(*a, **k):
            return _Resp()

    monkeypatch.setattr(ptyd_client, "_c", lambda: _Client())
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pid))
    monkeypatch.setattr(actions.holo_terminal, "list_panes",
                        lambda: [{"pane_id": "f2848bd4a092", "addr": "f2848bd4a092"}])
    from api.pane_actions import api_pane_send
    asyncio.run(api_pane_send("f2848bd4a092",
                              {"pane_id": "f2848bd4a092", "text": "hello", "enter": True}))
    path = Path(store._find_chat_file(store.lookup_chat_id(_pane())))
    assert "- user [observatory_sendbox#7]" in path.read_text(encoding="utf-8")


def _real_ptyd(monkeypatch):
    """A ptyd stand-in running ptyd's REAL input ledger behind the real HTTP client seam.

    Everything above it — ptyd_client, actions, the send route, chat_history — runs unmodified,
    and the assembly under test is ptyd's own code rather than a hand-written idea of it. The
    stubs that merely returned ``{ok, sent}`` described a pane that took the bytes and submitted
    nothing, which is how a broken composer path passed every test in this file.
    """
    import base64

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "pty_terminal"))
    from ptyd.input_ledger import InputLedger, is_human

    from observatory import actions, ptyd_client
    led = InputLedger()

    class _Resp:
        def __init__(self, body):
            self.status_code, self._body = 200, body

        def json(self):
            return self._body

    class _Client:
        @staticmethod
        def post(url, json=None, timeout=None):
            data = base64.b64decode((json or {}).get("data_b64", ""))
            src = str((json or {}).get("source") or "")
            msgs, *_ledger_state = led.assemble(data, src if is_human(src) else None,
                                                atomic=bool((json or {}).get("atomic")))
            events = led.commit(msgs, src if is_human(src) else None)
            return _Resp({"ok": True, "written": len(data), "dropped": 0, "input_seq": led.seq,
                          "input_events": events, "session_started_at": 1718524530.0})

        @staticmethod
        def get(url, params=None, timeout=None):
            # A screen read answers like ptyd's /snapshot: this stand-in's pane shows nothing.
            # (Added 2026-11-12: the send funnel's pop-up guard reads the screen before every
            # AUTOMATED write and refuses one it cannot read — without this the machine writes
            # these tests are about would be refused before reaching the ledger.)
            return _Resp({"bytes": ""})

    monkeypatch.setattr(ptyd_client, "_c", lambda: _Client())
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pid))
    monkeypatch.setattr(actions.holo_terminal, "list_panes",
                        lambda: [{"pane_id": "f2848bd4a092", "addr": "f2848bd4a092"}])
    return led


def _send_route(payload):
    import asyncio

    from api.pane_actions import api_pane_send
    return asyncio.run(api_pane_send("f2848bd4a092", {"pane_id": "f2848bd4a092", **payload}))


def test_the_two_call_composer_records_exactly_one_turn(chatdir, monkeypatch):
    """THE PATH THE OPERATOR ACTUALLY CLICKS. Both composers (static/app.js:1322 and :5635) send
    the text in one call and its Enter in a SECOND call. Every test here used the one-call
    `{text, enter:true}` form, so a chain that recorded NOTHING for the real UI passed all of
    them: the Enter arrived with no declared source, ptyd assembled the line and then refused to
    record it as anybody's, and the message was gone."""
    _real_ptyd(monkeypatch)
    _send_route({"text": "hello from the box"})        # nothing submitted yet
    assert store.lookup_chat_id(_pane()) is None or _users(_pane()) == []
    _send_route({"key": "enter"})                      # …this is the submit
    assert _users(_pane()) == [("hello from the box", ingress.SENDBOX)]
    assert [t["input_seq"] for t in _turns(_pane()) if t["role"] == "user"] == [1]


def test_two_identical_two_call_sends_stay_two_turns(chatdir, monkeypatch):
    """Card requirement 4 on the real path: identity is the sequence number, not the sentence."""
    _real_ptyd(monkeypatch)
    for _ in range(2):
        _send_route({"text": "hi"})
        _send_route({"key": "enter"})
    assert _users(_pane()) == [("hi", ingress.SENDBOX)] * 2
    assert [t["input_seq"] for t in _turns(_pane()) if t["role"] == "user"] == [1, 2]


def test_a_line_a_machine_helped_compose_is_not_quoted_as_a_user_turn(chatdir, monkeypatch):
    """A PTY has one input line. Machine bytes left in it (a /model with no Enter, a briefing whose
    Enter was dropped) concatenate with the operator's next message in the child's line editor.
    That IS what gets submitted, and ptyd numbers it — but nobody wrote it, so the transcript must
    not put it in the operator's mouth."""
    from observatory import actions
    led = _real_ptyd(monkeypatch)
    actions.send_to_pane_by_id("f2848bd4a092", text="/model gpt-5")     # machine: no source
    _send_route({"text": "what is the weather", "enter": True})
    assert led.since(0)[0]["mixed"] is True                             # ptyd kept it, marked
    assert store.lookup_chat_id(_pane()) is None or _users(_pane()) == []


def test_whitespace_a_machine_left_does_not_swallow_the_composer_turn(chatdir, monkeypatch):
    """…and the same rule must not fire when nobody's WORDS were mixed. A machine write that left
    only whitespace in the shared line made the operator's next composer message read as part
    machine, and this route drops a mixed submission with a log line — so a turn the operator
    watched go out was simply absent from the transcript, with nothing to say it had existed.
    Quarantine has to cost the operator nothing when the text really is theirs."""
    from observatory import actions
    led = _real_ptyd(monkeypatch)
    actions.send_to_pane_by_id("f2848bd4a092", text="  ")      # machine: no source, no submit
    _send_route({"text": "the words are mine"})
    _send_route({"key": "enter"})
    assert "mixed" not in led.since(0)[0]
    assert _users(_pane()) == [("the words are mine", ingress.SENDBOX)]


def test_a_replayed_ledger_event_does_not_duplicate_the_turn(chatdir):
    """What a consumer does after a restart with a lost or stale checkpoint: it re-reads events the
    chat already holds. No text comparison could tell that replay from the same sentence genuinely
    sent twice — the sequence number can, and it is in the heading."""
    p = _pane()
    store.append_user_message(p, "hi", now=_t(0), source=ingress.SENDBOX, input_seq=1)
    store.append_user_message(p, "hi", now=_t(1), source=ingress.SENDBOX, input_seq=2)
    again = store.append_user_message(p, "hi", now=_t(2), source=ingress.SENDBOX, input_seq=1)
    assert again["appended"] is False and again["skipped"] == "replayed_seq"
    assert len([t for t in _turns(p) if t["role"] == "user"]) == 2


def test_replay_protection_survives_a_restart(chatdir):
    """…and it has to come off DISK, because the restart is exactly when it gets tested."""
    p = _pane()
    store.append_user_message(p, "only once", now=_t(0), source=ingress.SENDBOX, input_seq=4)
    store._DEDUP_CACHE.clear()                       # the process died; the caches went with it
    again = store.append_user_message(p, "only once", now=_t(1), source=ingress.SENDBOX,
                                      input_seq=4)
    assert again["appended"] is False
    assert len([t for t in _turns(p) if t["role"] == "user"]) == 1


def test_a_failed_append_leaves_the_sequence_open_for_the_retry(chatdir, monkeypatch):
    """AT MOST ONCE, NEVER NONE. Acknowledging the sequence before the write means a failed append
    — a full disk, a permission slip — leaves the store believing it already holds a turn that is
    on no disk anywhere, and the retry, the one chance to save it, is refused as a replay. A gate
    built to stop a turn being written twice must not start writing it zero times."""
    p = _pane()
    tries = {"n": 0}
    real_append = store._append_section

    def _tear_once(chat_id, heading, body):
        """A full disk does not fail cleanly: it takes some bytes and THEN raises, leaving the
        file ending mid-heading. Modelling it as a no-op would certify a recovery that does not
        survive its own stated trigger."""
        tries["n"] += 1
        if tries["n"] == 1:
            with open(store._resolve_path(chat_id), "a", encoding="utf-8") as fh:
                fh.write(f"## {heading}"[:20])
            raise OSError(28, "No space left on device")
        return real_append(chat_id, heading, body)

    monkeypatch.setattr(store, "_append_section", _tear_once)
    with pytest.raises(OSError):
        store.append_user_message(p, "the only copy", now=_t(0), source=ingress.SENDBOX,
                                  input_seq=1)
    assert _users(p) == []                                   # the turn is nowhere yet
    again = store.append_user_message(p, "the only copy", now=_t(1), source=ingress.SENDBOX,
                                      input_seq=1)
    assert again["appended"] is True
    assert _users(p) == [("the only copy", ingress.SENDBOX)]
    # …and the sequence is still spent exactly once: the retry that SUCCEEDED closed it.
    third = store.append_user_message(p, "the only copy", now=_t(2), source=ingress.SENDBOX,
                                      input_seq=1)
    assert third["skipped"] == "replayed_seq" and len(_users(p)) == 1
    # …and it is closed ON DISK, so the restart that causes a replay cannot reopen it. Without the
    # line-boundary guard the retry's heading lands on the torn line, where no reader can see it.
    assert store._seed_ledger_keys(store.lookup_chat_id(p)) == {f"{ingress.SENDBOX}#1"}


def test_a_failed_frontmatter_stamp_is_tried_again_instead_of_lied_about(chatdir, monkeypatch):
    """The same shape as the sequence gate, eleven lines below it. Both frontmatter stamps run
    once per chat, and the flag that makes them once must mean "it is on disk" — these helpers
    swallow their own write errors, so setting it first burned the only attempt in silence:
    `sendbox_seen()` answered True from cache and False forever after the next restart, for a chat
    the composer demonstrably drove."""
    p = _pane()
    broken = {"stamps": True}
    real_write = store._atomic_write_text

    def _fail_the_stamps(path, text):
        if broken["stamps"] and ("sendbox:" in text or "session_started_at:" in text):
            raise OSError(13, "Permission denied")
        return real_write(path, text)

    monkeypatch.setattr(store, "_atomic_write_text", _fail_the_stamps)
    store.append_user_message(p, "one", now=_t(0), source=ingress.SENDBOX, input_seq=1,
                              session_started_at=1718524530.0)
    chat_id = store.lookup_chat_id(p)
    assert store.sendbox_seen(chat_id) is False              # not stamped, and it does not pretend
    broken["stamps"] = False
    store.append_user_message(p, "two", now=_t(1), source=ingress.SENDBOX, input_seq=2,
                              session_started_at=1718524530.0)
    assert store.sendbox_seen(chat_id) is True               # the next turn tried again
    assert store.read_chat(chat_id)["session_started_at"] == "1718524530.0"
    assert len(_users(p)) == 2                               # and no turn was ever at risk


def test_a_dropped_tail_does_not_erase_the_line_that_was_submitted(chatdir, monkeypatch):
    """The failure path THROUGH THE REAL ADAPTER — stubbing above ``actions`` cannot see this.

    ptyd answers ``ok=false`` (it dropped the tail) while reporting a COMMITTED event for the line
    that did land. The route handles that correctly, but ``actions.send_to_pane_by_id`` returned its
    generic failure object and threw the ledger away, so the route never saw the event and a
    genuinely submitted line vanished from the transcript. The response stays 409 — the send as a
    whole did fail — while the message the pane really received is recorded."""
    import asyncio

    from observatory import actions, ptyd_client

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"ok": False, "written": 7, "dropped": 8, "input_seq": 1,
                    "session_started_at": 1718524530.0,
                    "input_events": [{"seq": 1, "source": ingress.SENDBOX, "at": 1.0,
                                      "text": "landed"}]}

    monkeypatch.setattr(ptyd_client, "_c", lambda: type("C", (), {"post": staticmethod(
        lambda *a, **k: _Resp())})())
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pid))
    monkeypatch.setattr(actions.holo_terminal, "list_panes",
                        lambda: [{"pane_id": "f2848bd4a092", "addr": "f2848bd4a092"}])
    from api.pane_actions import api_pane_send
    resp = asyncio.run(api_pane_send("f2848bd4a092",
                                     {"pane_id": "f2848bd4a092", "text": "landed\rdropped",
                                      "enter": True}))
    assert resp.status_code == 409                       # the send failed, and says so
    path = Path(store._find_chat_file(store.lookup_chat_id(_pane())))
    assert "- user [observatory_sendbox#1]" in path.read_text(encoding="utf-8")
    assert _users(_pane()) == [("landed", ingress.SENDBOX)]   # only what ptyd committed


def test_a_refused_send_is_recorded_nowhere(chatdir, monkeypatch):
    """A message the PTY layer refused was never said to anybody — the transcript must not claim
    it was."""
    resp = _drive_send(monkeypatch, {"ok": False, "sent": False, "error": "pane closed"},
                       text="never delivered")
    assert resp.status_code == 409
    assert store.lookup_chat_id(_pane()) is None or _users(_pane()) == []


def test_an_accepted_but_unsent_result_is_recorded_nowhere(chatdir, monkeypatch):
    """``ok`` without ``sent`` is not delivery — both flags gate the record."""
    _drive_send(monkeypatch, {"ok": True, "sent": False}, text="half a send")
    assert store.lookup_chat_id(_pane()) is None or _users(_pane()) == []


def test_a_control_only_send_creates_no_turn(chatdir, monkeypatch):
    import asyncio

    from observatory import actions
    monkeypatch.setattr(actions, "send_to_pane_by_id",
                        lambda pid, **kw: {"ok": True, "sent": True}, raising=False)
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pid))
    from api.pane_actions import api_pane_send
    asyncio.run(api_pane_send("f2848bd4a092", {"pane_id": "f2848bd4a092", "key": "escape"}))
    assert store.lookup_chat_id(_pane()) is None or _users(_pane()) == []


# ── STREAM SEPARATION ────────────────────────────────────────────────────────

def test_the_conversation_stream_holds_only_real_turns(chatdir):
    """Tool and result rows keep their own stores; they never enter the chat file — including
    through the user door, which is the one that attributes words to a person."""
    p = _pane()
    _sweep(p, ["❯ user", "run it", "", "● assistant", "Running now.", "",
                            "[tool: Bash(python3 -m py_compile hello.py)]",
                            "[result: COMPILE OK]"], source="codex", now=_t(0))
    text = Path(store._find_chat_file(store.lookup_chat_id(p))).read_text(encoding="utf-8")
    assert "[tool:" not in text and "[result:" not in text
    assert _users(p) == [("run it", ingress.DIRECT)]
    assert _asst(p) == ["Running now."]


def _arming_scan_paths(pkg):
    """The literal-copy scan's real file list — package top level plus the five named
    subpackages, shallow — so the recount guard grades the list the scan actually walks."""
    return (list(pkg.glob("*.py")) + list(pkg.glob("scripts/*.py"))
            + list(pkg.glob("chat_history/*.py"))
            + list(pkg.glob("chat_history/adapters/*.py")) + list(pkg.glob("runtime/*.py"))
            + list(pkg.glob("api/*.py")))


def test_the_production_arming_list_is_written_in_exactly_one_place():
    """2.6: the screen-lane arming list was a LITERAL in two places.

    `observatory/config.py` shipped it and `scripts/simulate_ingress_both_sides.py` carried its
    own copy, so the simulator could go on proving a configuration production had stopped
    shipping — the exact failure the "test what SHIPS" rule exists to prevent, and the reason
    claude and codex being unarmed has to be re-derived by hand every time someone asks.

    The guard is shaped like the V1-port one: find the list as a LITERAL anywhere outside the
    single definition, and fail naming the file. A caller that needs it imports
    `config.DEFAULT_DIRECT_TERMINAL_KINDS`.
    """
    import ast
    from pathlib import Path

    from observatory import config

    shipped = set(config.DEFAULT_DIRECT_TERMINAL_KINDS)
    assert shipped, "the production arming list is empty — that is not a configuration"
    pkg = Path(config.__file__).resolve().parents[1]
    definition = (pkg / "observatory" / "config.py").resolve()
    offenders = []
    for path in _arming_scan_paths(pkg):
        if path.resolve() == definition:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:                                             # pragma: no cover
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                continue
            values = {e.value for e in node.elts
                      if isinstance(e, ast.Constant) and isinstance(e.value, str)}
            # A COPY is a literal whose string set is EXACTLY the shipped one. A looser
            # "most of the names overlap" rule flags every list of all eight CLIs — the armed
            # six are a subset of them — and `train_store.VALID_AGENTS`,
            # `api/pane_live.py`'s history kinds and this driver's REQUIRED_CLIS are all
            # legitimately different lists that happen to contain the six.
            if values == shipped:
                offenders.append(f"{path.relative_to(pkg)}:{node.lineno}")
    assert not offenders, (
        "the production arming list is duplicated as a literal — import "
        "`config.DEFAULT_DIRECT_TERMINAL_KINDS` instead:\n  " + "\n  ".join(offenders))


def test_the_arming_list_scan_walks_the_tree_it_claims():
    """``assert shipped`` pins the LIST, not the walk: the five globs could all come
    back empty (a moved package, a renamed subdir) and the scan would report no copies
    of a list it never looked at. The scanned set must equal an independent recount of
    the same five roots (os.walk — root-relative by construction), failing in BOTH
    directions, and every root must still exist."""
    from observatory import config
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    pkg = Path(config.__file__).resolve().parents[1]
    roots = [pkg, pkg / "scripts", pkg / "chat_history", pkg / "chat_history" / "adapters",
             pkg / "runtime", pkg / "api"]
    missing = [r.name or str(r) for r in roots if not r.is_dir()]
    assert not missing, f"arming-scan roots that no longer exist — stale scope: {missing}"
    assert_sweep_matches_recount(
        _arming_scan_paths(pkg),
        recount_tree_files(roots, suffixes=(".py",), recursive=False),
        what="the arming-list literal-copy scan")


# ── an unaligned window (live antigravity 2026-12-13, pane 536dc0afd06e) ────────────────────
#
# `/resume` redrew an older conversation the chat never held, and the parser listed the window
# starting from a turn the chat already had — so the window's head never equals the stored tail,
# no position ever lines up, and every repaint wrote the resumed turns again: "hi" 69 times, 641
# of the chat's 662 user turns.

_RESUMED = ["❯ user", "write the plan", "", "● assistant", "Plan written.", "",
            "❯ user", "hi", "", "● assistant", "Hello.", "",
            "❯ user", "Git first", "", "● assistant", "Repo created.", "",
            "❯ user", "now the cards", "", "● assistant", "Cards written.", ""]


def test_a_window_that_never_aligns_does_not_write_its_turns_again(chatdir):
    p = _pane(runtime="antigravity")
    store.append_user_message(p, "write the plan", now=_t(0), source=ingress.SENDBOX)
    store.append_user_message(p, "now the cards", now=_t(1), source=ingress.SENDBOX)
    for i in range(6):                       # the same window, repainted
        _sweep(p, _RESUMED, source="antigravity", now=_t(i + 2))
    texts = [t for t, _s in _users(p)]
    assert sorted(texts) == ["Git first", "hi", "now the cards", "write the plan"]


def test_an_unaligned_window_still_writes_a_text_it_shows_more_often_than_held(chatdir):
    """The guard compares COUNTS, so a message the window really shows twice is still two."""
    p = _pane(runtime="antigravity")
    store.append_user_message(p, "first", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "go", "", "● assistant", "ok", "",
               "❯ user", "go", "", "● assistant", "ok again", ""],
           source="antigravity", now=_t(1))
    assert [t for t, _s in _users(p)].count("go") == 2


def test_the_cut_off_end_of_a_reply_word_is_not_a_typed_turn(chatdir):
    """Live antigravity 2026-12-14: with /usage drawn over the screen, the parser read the end
    of a reply row as the prompt `audit_reje` and the chat stored it 77 times."""
    p = _pane(runtime="antigravity")
    reply = "The driver runs table_split -> audit_reject -> git_rollback end to end."
    store.append_user_message(p, "add the simulator", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, ["❯ user", "add the simulator", "", "● assistant", reply, "",
               "❯ user", "audit_reje", ""], source="antigravity", now=_t(1))
    assert [t for t, _s in _users(p)] == ["add the simulator"]


def test_a_short_message_that_is_a_whole_word_of_the_reply_is_kept(chatdir):
    p = _pane(runtime="antigravity")
    _sweep(p, ["❯ user", "start", "", "● assistant", "Say continue when ready.", "",
               "❯ user", "continue", "", "● assistant", "Continuing.", ""],
           source="antigravity", now=_t(0))
    assert [t for t, _s in _users(p)] == ["start", "continue"]
