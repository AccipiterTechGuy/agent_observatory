"""The obs SEND BOX as an ingress door — and what it does NOT own.

SUPERSEDED CONTRACT. Operator decision 2026-07-23 (``ddb5749``) made this route the ONLY
user-turn writer and had every pane parsed assistant-only; these tests pinned that. The rule left
input typed straight into a pane unrecorded — live evidence
``fixtures/chat/evidence_chat_20260802_153730_08eca863.md`` — and, because the assistant turn
position is counted from stored user turns, broke the assistant side with it. This card restores
the terminal as the second ingress door (``chat_history/ingress.py``).

What this file pins NOW:

* the route records its turn SYNCHRONOUSLY, at ingress, as ``observatory_sendbox``, and only for
  a send the PTY layer confirmed — a refused send records nothing;
* its append is unconditional per SEND: the same text sent twice is TWO turns;
* the sweep parses BOTH roles for every pane (``emit_user=True``), and the CLI's echo of a
  send-box turn reconciles onto it by position instead of duplicating it — which is the property
  the old rule bought by amputation and this one gets by identity;
* a turn typed DIRECTLY into a pane (or engine-typed into a crew pane) is now archived, as
  ``direct_terminal``, exactly once;
* ``sendbox_seen`` stays CHAT-level metadata (frontmatter stamp, re-armed after a restart);
  per-TURN provenance is the heading marker.
"""
from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone

import pytest

from observatory import antigravity_transcript as at
from observatory import config
from observatory import kimi_transcript as kt

store = importlib.import_module("chat_history.store")
loops = importlib.import_module("runtime.loops")
ownership = importlib.import_module("loop_engine.ownership")

_T0 = datetime(2026, 7, 23, 12, 0, 0, tzinfo=timezone.utc)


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


@pytest.fixture
def not_owned(monkeypatch):
    """No pane is crew/train-owned unless a test says otherwise (deterministic ownership)."""
    monkeypatch.setattr(ownership, "owned_pane_ids", lambda *a, **k: {})


def _pane(pane_id="K1", runtime="kimi", command="kimi"):
    return {"pane_id": pane_id, "addr": pane_id, "pid": 4242, "process_start_time": 1.0,
            "runtime": runtime, "command": command, "cwd": "/tmp/ws"}


def _sweep_env(chatdir, monkeypatch, *, kind, pane_id, screen):
    """Wire runtime.loops._archive_chat_history_once for one live pane of `kind`."""
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ARCHIVE_KINDS", (kind,))
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_SOURCES", (kind,))
    monkeypatch.setattr(loops.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": pane_id, "agent_kind": kind, "command": kind}])
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(store, "resolve_pane",
                        lambda pid: _pane(pane_id=pid, runtime=kind, command=kind))
    monkeypatch.setattr(loops, "_sync_code_and_tools", lambda *a, **k: None)
    monkeypatch.setattr(loops, "_archive_watch", {})


def _sweep_live(times=3):
    """The archive sweep, run the way a LIVE pane gets it — the same screen more than once.
    The store holds a terminal-side candidate until it SURVIVES a re-render
    (chat_history.store._DIRECT_CONFIRM_SWEEPS), and the change-watcher would skip a
    byte-identical capture, so the gate is cleared between runs."""
    for _ in range(times):
        loops._archive_watch.clear()
        loops._archive_chat_history_once()


def _turns(pane):
    rec = store.read_chat(store.lookup_chat_id(pane))
    return [(t["role"], t["text"]) for t in (rec or {}).get("turns_detail", [])]


def _roles(pane, role):
    return [text for r, text in _turns(pane) if r == role]


def _sources(pane):
    """Each user turn's ingress door, in order (chat_history/ingress.py)."""
    rec = store.read_chat(store.lookup_chat_id(pane))
    return [t["source"] for t in (rec or {}).get("turns_detail", []) if t["role"] == "user"]


# --- fixtures shaped like the real screens ----------------------------------

# kimi after the first exchange (echo + settled reply visible).
_KIMI_T1 = "✦ hi\n\n● Hi! How can I help?\n"
# kimi after the second exchange.
_KIMI_T2 = ("✦ hi\n\n● Hi! How can I help?\n\n"
            "✦ tell a story\n\n● Once upon a time, a terminal learned to listen.\n")
# antigravity settled first exchange.
_AGY_T1 = "> hi\n\n  Hi there, operator.\n\n>\n? for shortcuts\n"
# The bug-#1 shape: the input-box echo frozen at SIX growth stages above the settled turn —
# the rows that used to multiply into extra user sections.
_AGY_ECHO_GROWTH = (
    "> t\n> te\n> tel\n> tell\n> tell a\n> tell a story\n"
    "▸ Thought for 2s, 312 tokens\n"
    "Once upon a time, a terminal learned to listen.\n"
    "? for shortcuts\n"
)


# --- the parsers' emit_user kwarg --------------------------------------------

def test_kimi_parse_emit_user_false_is_assistant_only():
    lines = ["✦ hi", "", "● Hi! How can I help?", "", "✦ tell a story", "", "● Once upon.", ""]
    both = kt.parse(lines, include_tools=False)
    assert both.count("❯ user") == 2 and both.count("● assistant") == 2
    asst = kt.parse(lines, include_tools=False, emit_user=False)
    assert "❯ user" not in asst                       # no user turn is emitted at all
    # …while the ASSISTANT extraction is untouched: same blocks, same order, same text.
    assert [l for l in asst if l] == ["● assistant", "Hi! How can I help?",
                                      "● assistant", "Once upon."]


def test_antigravity_parse_emit_user_false_is_assistant_only():
    lines = ["> hi", "", "  Hello from Antigravity.", "", ">", "? for shortcuts"]
    both = at.parse(lines)
    assert both[:2] == ["❯ user", "hi"] and "● assistant" in both
    asst = at.parse(lines, emit_user=False)
    assert "❯ user" not in asst
    assert [l for l in asst if l] == ["● assistant", "Hello from Antigravity."]


def test_antigravity_parse_emit_user_false_drops_the_in_flight_submission():
    """A reply-less final turn (text being typed/submitted) emits NOTHING — the send box
    already recorded it; there is no settled assistant content to carry yet."""
    typed = ["> hi", "", "  Hello.", "", "> being typed now"]
    assert at.parse(typed) == ["❯ user", "hi", ""]
    assert at.parse(typed, emit_user=False) == []


def test_emit_user_defaults_true_for_every_caller():
    """The kwarg still exists (a caller may want an assistant-only stream), but BOTH roles is
    the default AND what the sweep now asks for."""
    assert "❯ user" in kt.parse(["✦ hi", "", "● hey", ""], include_tools=False)
    assert "❯ user" in at.parse(["> hi", "", "  hey", "", ">", "? for shortcuts"])


# --- the sendbox_seen metadata ------------------------------------------------

def test_sendbox_seen_set_only_by_the_send_route(chatdir):
    p = _pane()
    assert store.sendbox_seen(store.lookup_chat_id(p) or "") is False
    # A plain append does NOT mark the chat: only the send route passes from_sendbox=True —
    # the stamp is provenance metadata (HOW the chat was driven), never set incidentally.
    store.append_user_message(p, "typed or swept", now=_t(0))
    cid = store.lookup_chat_id(p)
    assert store.sendbox_seen(cid) is False
    # The send route's append (from_sendbox=True) is what stamps it.
    store.append_user_message(p, "via the obs send box", now=_t(1), from_sendbox=True)
    assert store.sendbox_seen(cid) is True


def test_sendbox_seen_is_durable_across_a_restart(chatdir):
    """The mark survives the process: the frontmatter stamp re-arms the in-memory flag,
    exactly like _seed_users rebuilds the ordinal anchor from the .md."""
    p = _pane()
    store.append_user_message(p, "hi", now=_t(0), from_sendbox=True)
    cid = store.lookup_chat_id(p)
    text = next(iter(chatdir.glob("chat_*.md"))).read_text(encoding="utf-8")
    assert "sendbox: true" in text                      # the durable half, in the frontmatter
    store._DEDUP_CACHE.clear()                          # obs restart: derived state is gone
    assert store.sendbox_seen(cid) is True              # …but the mark is re-read from the file


def test_sendbox_seen_survives_delete_and_never_raises(chatdir):
    p = _pane()
    store.append_user_message(p, "hi", now=_t(0), from_sendbox=True)
    cid = store.lookup_chat_id(p)
    assert store.delete_chat(cid)["deleted"] is True
    assert store.sendbox_seen(cid) is False             # file gone, cache evicted
    assert store.sendbox_seen("") is False
    assert store.sendbox_seen(None) is False
    assert store.sendbox_seen("chat_20990101_000000_deadbeef") is False


# --- the sweep wiring: assistant-only everywhere -------------------------------

def test_sweep_parses_both_roles_even_without_sendbox_activity(chatdir, monkeypatch, not_owned):
    """No classification either way: a pane that NEVER saw the send box is swept for both
    roles too, so the turn typed straight into it IS archived — with terminal provenance."""
    seen = {}
    real_parse = kt.parse
    monkeypatch.setattr(loops.kimi_transcript_mod, "parse",
                        lambda lines, **kw: seen.update(kw) or real_parse(lines, **kw))
    _sweep_env(chatdir, monkeypatch, kind="kimi", pane_id="K1", screen=_KIMI_T1)
    _sweep_live()
    assert seen.get("emit_user") is True                 # unconditionally — every pane
    assert _roles(_pane(), "user") == ["hi"]             # the typed turn IS archived
    assert _sources(_pane()) == [store.ingress.DIRECT]
    assert _roles(_pane(), "assistant") == ["Hi! How can I help?"]


def test_send_box_turn_then_sweep_stores_one_user_section(chatdir, monkeypatch, not_owned):
    """The core flow: the send route records the turn; the sweep then parses assistant-only
    and the PTY echo of that same turn is NEVER stored — no matter how it repaints."""
    p = _pane()
    store.append_user_message(p, "hi", now=_t(0), from_sendbox=True)   # /api/pane/{addr}/send
    seen = {}
    real_parse = kt.parse
    monkeypatch.setattr(loops.kimi_transcript_mod, "parse",
                        lambda lines, **kw: seen.update(kw) or real_parse(lines, **kw))
    _sweep_env(chatdir, monkeypatch, kind="kimi", pane_id="K1", screen=_KIMI_T1)
    _sweep_live()
    assert seen.get("emit_user") is True
    # Exactly ONE user section — the send box's own — carrying its real timestamp and door.
    assert _roles(p, "user") == ["hi"]
    assert _sources(p) == [store.ingress.SENDBOX]
    assert _roles(p, "assistant") == ["Hi! How can I help?"]


def test_antigravity_input_box_echo_growth_stores_zero_extra_user_sections(
        chatdir, monkeypatch, not_owned):
    """Bug #1, reproduced: SIX frozen growth frames of the input-box echo sit above the
    settled turn. The parser never emits a user turn, so the echo cannot multiply — it is
    not deduped, it is never born."""
    p = _pane(pane_id="A1", runtime="antigravity", command="agy")
    store.append_user_message(p, "tell a story", now=_t(0), from_sendbox=True)
    _sweep_env(chatdir, monkeypatch, kind="antigravity", pane_id="A1", screen=_AGY_ECHO_GROWTH)
    for _ in range(4):                                  # sweep every growth frame again
        _sweep_live()
    assert _roles(p, "user") == ["tell a story"]        # the send box's one — and ONLY it
    assert _roles(p, "assistant") == ["Once upon a time, a terminal learned to listen."]


def test_first_turn_bootstrap_then_assistant_only(chatdir, monkeypatch, not_owned):
    """The bootstrap sequence, end to end: send-box turn N=1 is stored by the send route; the
    sweep dedups/ignores its PTY echo; turns N>=2 arrive assistant-only. No turn dropped,
    none duplicated, order preserved."""
    p = _pane()
    _sweep_env(chatdir, monkeypatch, kind="kimi", pane_id="K1", screen=_KIMI_T1)
    # N=1: the send route writes the turn (real timestamp); the sweep then sees its echo.
    store.append_user_message(p, "hi", now=_t(0), from_sendbox=True)
    _sweep_live()
    assert _roles(p, "user") == ["hi"]                  # echo stored zero times
    # N=2: same again — the parse is assistant-only from here on.
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda *a, **k: _KIMI_T2)
    store.append_user_message(p, "tell a story", now=_t(2), from_sendbox=True)
    _sweep_live()
    _sweep_live()
    assert _turns(p) == [
        ("user", "hi"),
        ("assistant", "Hi! How can I help?"),
        ("user", "tell a story"),
        ("assistant", "Once upon a time, a terminal learned to listen."),
    ]


def test_user_turns_carry_their_send_box_timestamp(chatdir, monkeypatch, not_owned):
    """Linear by time, one section per turn: the send-box turns keep the moment they were
    SAID; the replies land after them, interleaved in send order."""
    p = _pane()
    _sweep_env(chatdir, monkeypatch, kind="kimi", pane_id="K1", screen=_KIMI_T1)
    store.append_user_message(p, "hi", now=_t(0), from_sendbox=True)
    _sweep_live()
    monkeypatch.setattr(loops.holo_terminal, "capture", lambda *a, **k: _KIMI_T2)
    store.append_user_message(p, "tell a story", now=_t(5), from_sendbox=True)
    _sweep_live()
    rec = store.read_chat(store.lookup_chat_id(p))
    detail = [(t["role"], t["when"], t["text"]) for t in rec["turns_detail"]]
    assert [d[0] for d in detail] == ["user", "assistant", "user", "assistant"]
    # "when said" is the SEND time, not the sweep time: t=0 / t=5 for the user turns,
    # strictly later sweep stamps for the replies (the sweep passes its own `now`).
    from chat_history import timekeeper
    assert detail[0][1] == timekeeper.now_local_label(_t(0))
    assert detail[2][1] == timekeeper.now_local_label(_t(5))
    assert [d[2] for d in detail[1::2]] == ["Hi! How can I help?",
                                            "Once upon a time, a terminal learned to listen."]


# --- the no-fallback guards -----------------------------------------------------

def test_crew_owned_pane_is_parsed_the_same_way(chatdir, monkeypatch):
    """Ownership changes nothing — there is no per-pane classification in either direction. A
    live crew pane's engine TYPES DIRECTLY (crew.drive → actions.send_to_pane_by_id, never the
    send route), so its prompts now land as direct_terminal turns beside the operator's
    send-box one, each recorded once."""
    monkeypatch.setattr(ownership, "owned_pane_ids", lambda *a, **k: {"K1": "crew"})
    p = _pane()
    store.append_user_message(p, "operator stepping in", now=_t(0), from_sendbox=True)
    seen = {}
    real_parse = kt.parse
    monkeypatch.setattr(loops.kimi_transcript_mod, "parse",
                        lambda lines, **kw: seen.update(kw) or real_parse(lines, **kw))
    _sweep_env(chatdir, monkeypatch, kind="kimi", pane_id="K1", screen=_KIMI_T2)
    _sweep_live()
    assert seen.get("emit_user") is True                 # ownership does NOT change the parse
    # The engine's typed prompts are archived as terminal turns, after the operator's.
    assert _roles(p, "user") == ["operator stepping in", "hi", "tell a story"]
    assert _sources(p) == [store.ingress.SENDBOX, store.ingress.DIRECT, store.ingress.DIRECT]
    assert _roles(p, "assistant") == ["Hi! How can I help?",
                                      "Once upon a time, a terminal learned to listen."]


def test_mixed_pane_keeps_both_doors_in_one_chat(chatdir, monkeypatch, not_owned):
    """THE limitation this card removes: an operator typing DIRECTLY into a pane's terminal
    (bypassing the send box) used to have that turn dropped. Now both doors land in the SAME
    chat, in order, each turn naming the door it came through."""
    p = _pane()
    store.append_user_message(p, "hi", now=_t(0), from_sendbox=True)
    # The operator then types a SECOND turn straight into the pane (no send route involved).
    _sweep_env(chatdir, monkeypatch, kind="kimi", pane_id="K1", screen=_KIMI_T2)
    _sweep_live()
    # duplicating it, and archives the SECOND prompt, which only the terminal ever saw.
    assert _roles(p, "user") == ["hi", "tell a story"]
    assert _sources(p) == [store.ingress.SENDBOX, store.ingress.DIRECT]
    assert _roles(p, "assistant") == ["Hi! How can I help?",
                                      "Once upon a time, a terminal learned to listen."]


def test_sync_messages_walks_an_assistant_only_stream(chatdir):
    """The store needs no structural change for an assistant-only block list: no user blocks
    to reconcile, the ordinal anchor stays put, and order is preserved across sweeps."""
    p = _pane()
    out = store.sync_messages(p, ["● assistant", "one", "", "● assistant", "two", ""],
                              source="kimi", now=_t(0))
    assert (out["users"], out["appended"]) == (0, 2)
    again = store.sync_messages(p, ["● assistant", "one", "", "● assistant", "two", ""],
                                source="kimi", now=_t(1))
    assert (again["users"], again["appended"]) == (0, 0)     # idempotent on a re-sweep
    assert _turns(p) == [("assistant", "one"), ("assistant", "two")]
