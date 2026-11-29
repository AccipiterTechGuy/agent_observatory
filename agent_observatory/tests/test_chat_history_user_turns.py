"""User turns from the PANE ITSELF: detected once, reconciled by position, never fabricated.

SUPERSEDES this file's previous contract. Operator decision 2026-07-23 (``ddb5749``) made the obs
send box the ONLY user-turn writer and had ``sync_messages`` drop every parser-discovered user
block; these tests pinned that drop. The rule cost the archive half of every conversation typed
directly into a pane — live evidence ``fixtures/chat/evidence_chat_20260802_153730_08eca863.md``
— and, because the assistant turn position is counted from stored user turns, it also broke the
assistant side. This card restores the terminal as a first-class ingress door
(``chat_history/ingress.py``), so the pins below are rewritten to the rule that replaced it:

    a parser-discovered user block is RECONCILED (by ordinal position) against what the chat
    already holds, and written only when it is genuinely new.

The lifecycle contract itself lives in ``test_chat_ingress_provenance.py``; what stays HERE is
what this file was always for — the same pins driven through the REAL claude parser, so a parser
change that breaks the shape the sweep depends on fails here too.
"""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest

from observatory import claude_transcript as ct
from observatory import config

ingress = importlib.import_module("chat_history.ingress")
store = importlib.import_module("chat_history.store")

_T0 = datetime(2026, 7, 19, 19, 44, 58, tzinfo=timezone.utc)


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


def _pane(pane_id="c150af046517"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242, "process_start_time": 1.0,
            "runtime": "claude", "command": "claude", "cwd": "/tmp/ws"}


def _screen(*rows):
    """A rendered claude screen -> the marker-line stream the sweep feeds chat_history."""
    return ct.parse(list(rows), include_tools=False)


def _sweep(pane, lines, *, source="claude", now=None, times=2):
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


def _turns(pane):
    rec = store.read_chat(store.lookup_chat_id(pane))
    return [(t["role"], t["text"]) for t in (rec or {}).get("turns_detail", [])]


def _roles(pane, role):
    return [text for r, text in _turns(pane) if r == role]


def _sources(pane):
    rec = store.read_chat(store.lookup_chat_id(pane))
    return [t["source"] for t in (rec or {}).get("turns_detail", []) if t["role"] == "user"]


# The original card's live symptom, verbatim: claude pane c150af046517, two operator messages
# typed straight into the pane, both visible on screen and both recovered by the parser.
_TYPED_SCREEN = (
    "❯ so commit those honest work maybe forgotten",
    "",
    "● I will commit them now.",
    "  Done.",
    "",
    "❯ push to main also",
    "",
    "● Pushed to main.",
    "",
)


# --- the rule itself ----------------------------------------------------------

def test_typed_user_turns_are_stored_once_each(chatdir):
    """A pane driven ENTIRELY by direct typing archives BOTH sides, in order.

    This is the exact assertion this file used to make in the negative. The turns the operator
    typed are the conversation; dropping them left a wall of replies answering questions nobody
    appears to have asked."""
    p = _pane()
    out = _sweep(p, _screen(*_TYPED_SCREEN), source="claude", now=_t(0))
    assert (out["users"], out["appended"]) == (2, 2)
    assert _turns(p) == [
        ("user", "so commit those honest work maybe forgotten"),
        ("assistant", "I will commit them now.\nDone."),
        ("user", "push to main also"),
        ("assistant", "Pushed to main."),
    ]
    assert _sources(p) == [ingress.DIRECT, ingress.DIRECT]


def test_sync_messages_reconciles_user_blocks_centrally(chatdir):
    """A hand-made BOTH-ROLES marker stream (what any CLI parser emits — user rows double as
    turn boundaries) stores each side once, in order, for every CLI at once."""
    p = _pane()
    lines = ["❯ user", "typed one", "", "● assistant", "reply one", "",
             "❯ user", "typed two", "", "● assistant", "reply two", ""]
    out = _sweep(p, lines, source="claude", now=_t(0))
    assert (out["users"], out["appended"]) == (2, 2)
    assert _turns(p) == [("user", "typed one"), ("assistant", "reply one"),
                         ("user", "typed two"), ("assistant", "reply two")]


def test_sweep_stores_the_typed_turns_from_a_typed_screen(chatdir, monkeypatch):
    """End to end through the archive sweep — the seam the live observatory runs on a timer."""
    from runtime import loops
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude",))
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": "c150af046517", "agent_kind": "claude"}])
    monkeypatch.setattr(loops.holo_terminal, "capture",
                        lambda addr, **kw: "\n".join(_TYPED_SCREEN))
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pid))
    monkeypatch.setattr(loops, "_sync_code_and_tools", lambda *a, **k: None)
    for _ in range(2):          # a live pane is swept repeatedly over one screen
        loops._archive_watch.clear()
        loops._archive_chat_history_once()
    assert _roles(_pane(), "user") == ["so commit those honest work maybe forgotten",
                                       "push to main also"]
    assert _roles(_pane(), "assistant") == ["I will commit them now.\nDone.",
                                            "Pushed to main."]


# --- the rule's own guarantees ----------------------------------------------

def test_idempotent_over_an_unchanged_screen(chatdir):
    """Sweeping the SAME screen N times stores every turn exactly once, no matter how long the
    operator's message sits on screen (~8 sweeps/minute over identical content). Idempotence is
    by CONSTRUCTION here — a position already held is skipped whatever it says — not merely
    because the change-watcher happened to skip the pane."""
    p = _pane()
    lines = _screen(*_TYPED_SCREEN)
    out = _sweep(p, lines, source="claude", now=_t(0))
    assert (out["users"], out["appended"]) == (2, 2)
    for i in range(1, 12):
        out = _sweep(p, lines, source="claude", now=_t(i))
        assert (out["users"], out["appended"]) == (0, 0)
    assert _roles(p, "user") == ["so commit those honest work maybe forgotten",
                                 "push to main also"]
    assert _roles(p, "assistant") == ["I will commit them now.\nDone.", "Pushed to main."]


def test_genuinely_repeated_message_is_stored_per_send(chatdir):
    """Identity is the TURN, not the text: the same message sent twice is TWO turns — through
    the send box, through the terminal, or one of each."""
    p = _pane()
    store.append_user_message(p, "continue", now=_t(0), source=ingress.SENDBOX)
    _sweep(p, _screen("❯ continue", "", "● ok", ""), source="claude", now=_t(1))
    store.append_user_message(p, "continue", now=_t(2), source=ingress.SENDBOX)   # sent again
    out = _sweep(
        p, _screen("❯ continue", "", "● ok", "", "❯ continue", "", "● ok again", ""),
        source="claude", now=_t(3))
    assert out["users"] == 0                       # both echoes align onto the two sent turns
    assert _roles(p, "user") == ["continue", "continue"]
    assert _sources(p) == [ingress.SENDBOX, ingress.SENDBOX]
    # …and the Conversation view must show BOTH — a same-role collapse that ate one would
    # silently undo the write rule.
    assert store.conversation_markers(store.lookup_chat_id(p)).count(store._MARK_USER) == 2


def test_scrolled_away_content_is_not_re_appended(chatdir):
    """The window shrinks to a suffix: nothing is re-appended, of either role."""
    p = _pane()
    _sweep(p, _screen(*_TYPED_SCREEN), source="claude", now=_t(0))
    out = _sweep(          # the first exchange scrolled off the top
        p, _screen("❯ push to main also", "", "● Pushed to main.", ""), source="claude", now=_t(1))
    assert (out["users"], out["appended"]) == (0, 0)
    assert _turns(p) == [
        ("user", "so commit those honest work maybe forgotten"),
        ("assistant", "I will commit them now.\nDone."),
        ("user", "push to main also"),
        ("assistant", "Pushed to main."),
    ]


def test_half_repainted_user_echo_stays_one_turn(chatdir):
    """A half-rendered turn and its completion are the SAME position, so the completion finishes
    the stored section in place — one message, one turn, one section — instead of landing beside
    the fragment."""
    p = _pane()
    a = _sweep(p, _screen("● ok", "", "❯ and then rest", ""), source="claude", now=_t(0))
    b = _sweep(p, _screen("● ok", "", "❯ and then restart the service", ""),
                            source="claude", now=_t(1))
    c = _sweep(p, _screen("● ok", "", "❯ and then restart the service", ""),
                            source="claude", now=_t(2))
    assert (a["users"], b["users"], c["users"]) == (1, 0, 0)
    assert _roles(p, "user") == ["and then restart the service"]
    assert _roles(p, "assistant") == ["ok"]               # the reply itself is stored once


def test_send_box_message_is_not_recorded_twice_by_the_sweep(chatdir):
    """The route's record and the sweep's parse share ONE chat and ONE turn sequence: the
    sweep's sight of that turn's on-screen echo stores nothing — one user section total, with
    the send-time stamp and the send-box provenance."""
    p = _pane()
    store.append_user_message(p, "run the tests", now=_t(0), source=ingress.SENDBOX)
    out = _sweep(                                        # …then the sweep sees it
        p, _screen("❯ run the tests", "", "● Running them.", ""), source="claude", now=_t(1))
    assert out["users"] == 0
    assert _roles(p, "user") == ["run the tests"]
    assert _sources(p) == [ingress.SENDBOX]


def test_state_reseeds_from_the_chat_file_after_restart(chatdir):
    """Derived state is rebuilt from the .md: after an obs restart a re-sweep appends nothing of
    either role — the reconciliation re-anchors against the turns the file already holds."""
    p = _pane()
    _sweep(p, _screen(*_TYPED_SCREEN), source="claude", now=_t(0))
    store._DEDUP_CACHE.clear()                                        # obs restart
    out = _sweep(p, _screen(*_TYPED_SCREEN), source="claude", now=_t(1))
    assert (out["users"], out["appended"]) == (0, 0)
    assert _roles(p, "user") == ["so commit those honest work maybe forgotten",
                                 "push to main also"]
    assert _roles(p, "assistant") == ["I will commit them now.\nDone.", "Pushed to main."]


def test_untrusted_source_writes_nothing(chatdir):
    """The is_trusted_source guard covers the sweep path too — never repaint-polluted scrape."""
    for bad in ("pty", "capture", "recorded-raw", None, ""):
        out = _sweep(_pane(), _screen(*_TYPED_SCREEN), source=bad, now=_t(0))
        assert out["ok"] is False and out["users"] == 0
    assert list(chatdir.glob("chat_*.md")) == []


# --- misattribution: typed text must never be stored as the assistant --------

_BOX_SCREEN = (
    "❯ so commit those honest work maybe forgotten",
    "",
    "● I will commit them now.",
    "  Done.",
    "",
    "╭──────────────────────────────────────────╮",
    "│ > push to main also                      │",
    "╰──────────────────────────────────────────╯",
)


def test_pending_input_box_is_never_stored_as_assistant(chatdir):
    """The operator's keystrokes are still in the CLI's input box when the sweep fires.

    They carry no role marker, so the open `● assistant` block used to swallow them and they
    were stored — and displayed — as the model's own words. That is worse than the missing
    turn: it is silently wrong rather than visibly absent. The chrome drop stands.
    """
    p = _pane()
    _sweep(p, _screen(*_BOX_SCREEN), source="claude", now=_t(0))
    assistant = "\n".join(_roles(p, "assistant"))
    assert assistant == "I will commit them now.\nDone."
    assert "push to main also" not in assistant
    assert "│" not in assistant and "╭" not in assistant


def test_unsubmitted_box_text_is_not_a_user_turn_either(chatdir):
    """…and it must not become a USER turn instead. Text sitting in the box has not been SENT;
    only the turn ABOVE it was. Once the operator submits it, the parser marks it `❯ user` and
    THAT is what gets recorded (below)."""
    p = _pane()
    _sweep(p, _screen(*_BOX_SCREEN), source="claude", now=_t(0))
    assert _roles(p, "user") == ["so commit those honest work maybe forgotten"]
    _sweep(p, _screen(*_TYPED_SCREEN), source="claude", now=_t(1))
    assert _roles(p, "user") == ["so commit those honest work maybe forgotten",
                                 "push to main also"]
    assert _roles(p, "assistant") == ["I will commit them now.\nDone.", "Pushed to main."]


def test_extract_blocks_drops_chrome_but_keeps_prose():
    """`_is_chrome` is narrow: only a pure box-frame row, or a bordered PROMPT row."""
    assert store._is_chrome("╭────────────╮") and store._is_chrome("╰────╯")
    assert store._is_chrome("│ > type here") and store._is_chrome("┃ ❯ type here")
    # real prose that merely mentions or draws these characters is NOT chrome
    assert not store._is_chrome("│ total 42 files │")
    assert not store._is_chrome("The ╭ character opens a box.")
    assert not store._is_chrome("> a quoted line")


# --- the alignment primitive itself -------------------------------------------
# The ordinal reconciliation is the load-bearing rule again (it decides every terminal-side
# user turn), so its contract stays pinned directly.

@pytest.mark.parametrize("stored, seen, expected", [
    ([], ["a"], 0),                                   # fresh chat -> everything is new
    (["a"], ["a"], 1),                                # unchanged screen
    (["a"], ["a", "a"], 1),                           # genuine repeat -> 1 new
    (["a", "a"], ["a", "a"], 2),                      # …and idempotent afterwards
    (["x", "a", "b"], ["a", "b"], 2),                 # scrolled: suffix still anchors
    (["x", "a", "b"], ["a", "b", "c"], 2),            # scrolled + one new
    (["a", "b"], ["c", "d"], 0),                      # window entirely past the tail
    (["a", "contx"], ["continue"], 0),                # not a prefix -> no false anchor
    (["a", "cont"], ["continue"], 1),                 # half-repaint -> same position
    (["a", "b"], ["b", "b"], 1),                      # repeat right after a scroll
])
def test_user_overlap_cases(stored, seen, expected):
    assert store._user_overlap(stored, seen) == expected


@pytest.mark.parametrize("stored, seen", [
    ("send the report", "send the report"),           # identical
    ("send the report now", "send the report"),       # half-rendered
    ("send the report now", "send the report\nnow"),  # re-wrapped by the CLI
    ("line one\nline two", "line one line two"),      # multiline flattened on screen
])
def test_pair_matches_survives_the_rewrap(stored, seen):
    assert store._pair_matches(stored, seen) is True


@pytest.mark.parametrize("stored, seen", [
    ("send the report", "delete the report"),
    ("yes", "no"),
    ("", "something"),
])
def test_pair_matches_still_tells_two_messages_apart(stored, seen):
    assert store._pair_matches(stored, seen) is False
