"""TURN TIMESTAMPS — "when said" chips in the Conversation + recordings views (2026-07-24).

The durable .md stamps every turn (``## <YYYY-MM-DD HH:MM:SS TZ> - user|assistant``; user = the
REAL send-box time, assistant = the sweep-append time), but the served marker stream dropped
them. This card surfaces the stamps ADDITIVELY: the marker-line stream stays byte-identical and
a parallel ``turns`` array — ``[{i, role, ts}]``, ``i`` indexing into ``lines`` — feeds a small
time chip per turn.

Pinned contracts (the card's §3):

  * ``conversation_markers`` output is BYTE-IDENTICAL before/after — it is now the thin
    ``lines``-only wrapper over ``conversation_markers_with_turns`` (the no-blast-radius pin);
  * ``_with_turns``: indices point at exactly the marker lines; roles match; a user ts is the
    send-box section ts; the streaming-partial collapse keeps the SURVIVOR's ts; empty → ([], []);
  * the ``max_lines`` tail-cap applies to BOTH lists in one place — a capped chat's indices
    still point at the right markers in the capped stream;
  * /api/session_log's .md lane carries ``turns`` (count == the marker count, realigned to the
    FINAL served stream after the serve-time cleans/compaction); the PTY lanes omit the key;
    a ``?tail=`` cut re-indexes the stamps too;
  * /recordings/{sid}'s conversation view renders the chips server-side (marker text intact)
    and applies the SAME provider-reply pairing as /api/session_log — a fast-follow chat never
    renders a reply below the next prompt there either; the raw replay is unchanged (no chips).
"""
from __future__ import annotations

import asyncio
import html
import importlib
import re
from datetime import datetime, timedelta, timezone

import pytest

from observatory import config
from observatory.transcript_merge import _compact_turns, _flatten_turns, _grok_clean_convo, _transcript_turns

store = importlib.import_module("chat_history.store")
pane_live = importlib.import_module("api.pane_live")
recordings_mod = importlib.import_module("api.recordings")
timekeeper = importlib.import_module("chat_history.timekeeper")
from recorder import store as recorder_store

_T0 = datetime(2026, 7, 24, 12, 0, 0, tzinfo=timezone.utc)


def _t(secs):
    return _T0 + timedelta(seconds=secs)


def _label(secs):
    """The exact section-heading stamp append_* writes for now=_t(secs)."""
    return timekeeper.now_local_label(_t(secs))


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


@pytest.fixture
def recdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs"
    monkeypatch.setattr(config, "RECORDER_DIR", d)
    monkeypatch.setattr(config, "RECORDER_ENABLED", True)
    recorder_store._reset_state()
    yield d
    recorder_store._reset_state()


def _httpx_or_skip():
    try:
        import httpx  # noqa: F401
        return httpx
    except Exception as exc:  # pragma: no cover
        pytest.skip(f"httpx unavailable ({exc})")


def _get(appmod, path):
    httpx = _httpx_or_skip()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get(path)

    return asyncio.run(_go())


def _pane(pane_id="P1", runtime="claude", command="claude", pid=4242, start=1.0):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid, "process_start_time": start,
            "runtime": runtime, "command": command, "cwd": "/tmp/ws"}


def _mk_chat(pane, turns, *, from_sendbox=True, start=0, step=5):
    """turns: [(role, text), ...] appended in order; user turns via the send route by default.
    Turn k is stamped at _t(start + k*step) — user = the send-box time, assistant = append time."""
    for i, (role, text) in enumerate(turns):
        if role == "user":
            store.append_user_message(pane, text, now=_t(start + i * step), from_sendbox=from_sendbox)
        else:
            store.append_assistant_message(pane, text, now=_t(start + i * step))
    return store.lookup_chat_id(pane)


def _patch_live_pane(appmod, monkeypatch, *, addr, kind, screen):
    """Fake a LIVE pane of `kind` for the /api/session_log lane (test_single_source_views' pattern)."""
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": addr, "pane_id": addr, "command": kind}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (4242, kind))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)


def _seed_recording(sid, text_lines, kind="antigravity", pid=999, created_at=1.0):
    pane = {"pane_id": sid, "agent_kind": kind, "command": kind, "session": f"{kind}-pane",
            "cwd": "", "created_at": created_at}
    if pid is not None:
        pane["pid"] = pid
    recorder_store.sync([pane], {sid: "\n".join(text_lines)}, now=1.0)


def _rec_body(html_text):
    """The recordings page's <pre> body, with the additive chip spans stripped (the marker-line
    text is what the pre-chip page served)."""
    m = re.search(r'<pre class="rec-body">(.*?)</pre>', html_text, re.S)
    if not m:
        return ""
    body = re.sub(r' ?<span class="rec-chip"[^>]*>[^<]*</span>', "", m.group(1))
    return html.unescape(body)


_MARK = {"user": "❯ user", "assistant": "● assistant"}


def _assert_turns_sound(lines, turns):
    """Every entry points at exactly its role's marker line, in stream order, in range."""
    assert [t["i"] for t in turns] == sorted(t["i"] for t in turns)
    for t in turns:
        assert 0 <= t["i"] < len(lines)
        assert lines[t["i"]] == _MARK[t["role"]]
        assert isinstance(t["ts"], str) and t["ts"]


# --- store: the additive sibling + the byte-identity pin ----------------------

def test_markers_byte_identical_wrapper_pin(chatdir):
    """THE no-blast-radius pin: conversation_markers is now a thin wrapper over the _with_turns
    walk — same lines, byte-identical, including the status-spinner drop + partial collapse."""
    p = _pane()
    store.append_user_message(p, "make snake", now=_t(0))
    store.sync_assistant_messages(
        p, ["● assistant", "I'll create snake.", "✽ Actualizing… (5s)", ""], source="claude", now=_t(5))
    store.sync_assistant_messages(
        p, ["● assistant", "I'll create snake. Done — it compiles.", ""], source="claude", now=_t(10))
    cid = store.lookup_chat_id(p)

    lines = store.conversation_markers(cid, max_lines=5000)
    wl, turns = store.conversation_markers_with_turns(cid, max_lines=5000)
    assert wl == lines                                     # the wrapper IS the shared walk
    # and the exact expected stream (semantics pinned, not just self-consistency):
    assert lines == ["❯ user", "make snake", "",
                     "● assistant", "I'll create snake. Done — it compiles.", ""]
    assert [t["i"] for t in turns] == [0, 3]
    assert [t["role"] for t in turns] == ["user", "assistant"]
    # max_lines applies identically through the wrapper
    assert store.conversation_markers(cid, max_lines=2) == lines[-2:]
    wl2, _ = store.conversation_markers_with_turns(cid, max_lines=2)
    assert wl2 == lines[-2:]


def test_with_turns_user_ts_is_the_sendbox_stamp(chatdir):
    """Each entry's ts is its section heading's: user turns the REAL send-box times, assistant
    the sweep-append times — and they equal the durable .md's own stamps exactly."""
    p = _pane()
    cid = _mk_chat(p, [("user", "hi"), ("assistant", "hello"),
                       ("user", "tell a story"), ("assistant", "once upon a time")])
    lines, turns = store.conversation_markers_with_turns(cid)
    _assert_turns_sound(lines, turns)
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    assert [t["ts"] for t in turns] == [_label(0), _label(5), _label(10), _label(15)]
    # … and they ARE the .md's section stamps (turns_detail is the parser of record)
    detail = [t["when"] for t in store.read_chat(cid)["turns_detail"]]
    assert [t["ts"] for t in turns] == detail


def test_with_turns_collapse_keeps_the_survivors_ts(chatdir):
    """A streaming partial collapses into the completed turn — the SURVIVOR's stamp goes with
    its text (the partial's stamp is dropped with it)."""
    p = _pane()
    store.append_user_message(p, "q", now=_t(0))
    store.sync_assistant_messages(p, ["● assistant", "ans", ""], source="claude", now=_t(5))
    store.sync_assistant_messages(p, ["● assistant", "answer, complete", ""], source="claude", now=_t(10))
    cid = store.lookup_chat_id(p)
    lines, turns = store.conversation_markers_with_turns(cid)
    assert [t["role"] for t in turns] == ["user", "assistant"]
    assert "answer, complete" in lines and "ans" not in lines
    assert turns[1]["ts"] == _label(10)                     # NOT the partial's _t(5)


def test_with_turns_empty_chat(chatdir):
    assert store.conversation_markers_with_turns("chat_20990101_000000_nope") == ([], [])
    assert store.conversation_markers("chat_20990101_000000_nope") == []
    # a minted-but-turnless chat (header only) is empty too
    cid = store.chat_for_pane(_pane(), now=_t(0))["chat_id"]
    assert store.conversation_markers_with_turns(cid) == ([], [])
    assert store.conversation_markers(cid) == []


def test_with_turns_cap_applies_to_both_lists_in_one_place(chatdir):
    """The trap case: a tail-capped chat must not shift an index. Cut BOTH mid-turn and at a
    marker boundary; every surviving entry still points at its own marker in the CAPPED stream,
    and the capped-away turns drop out of the array entirely."""
    p = _pane()
    turns_spec = []
    for k in range(6):
        turns_spec.append(("user", f"question {k} line1\nquestion {k} line2"))
        turns_spec.append(("assistant", f"answer {k} line1\nanswer {k} line2\nanswer {k} line3"))
    cid = _mk_chat(p, turns_spec, step=1)
    full_lines, full_turns = store.conversation_markers_with_turns(cid, max_lines=5000)
    assert len(full_turns) == 12

    for cap in (7, 8, 13, len(full_lines) - 1):             # mid-turn + boundary cuts
        lines, turns = store.conversation_markers_with_turns(cid, max_lines=cap)
        assert lines == full_lines[-cap:]                   # same capping as before
        assert store.conversation_markers(cid, max_lines=cap) == lines
        cut = len(full_lines) - len(lines)
        # Only ``i`` shifts — every other field (role, ts, and a user turn's ingress ``source``)
        # rides along untouched, so the cap can never strip a turn's provenance.
        expected = [{**t, "i": t["i"] - cut} for t in full_turns if t["i"] >= cut]
        assert turns == expected                            # shifted, capped-away dropped
        _assert_turns_sound(lines, turns)
        # the stamps are still the RIGHT turns' stamps, not shifted-by-the-cut ones
        by_role = [t["role"] for t in turns]
        assert by_role == [t["role"] for t in expected]


# --- pane_live._align_turns_to_lines: re-indexing after serve-time hygiene -----

def test_align_noop_when_stream_unchanged():
    md = ["❯ user", "q", "", "● assistant", "a", ""]
    turns = [{"i": 0, "role": "user", "ts": "u0"}, {"i": 3, "role": "assistant", "ts": "a1"}]
    assert pane_live._align_turns_to_lines(md, md, turns, "claude") == turns


def test_align_merge_shows_the_survivors_ts():
    """_compact_turns merges the partial reply into the fuller one (survivor = the longer body,
    verbatim): the displayed turn carries the stamp of the render being shown."""
    md = ["❯ user", "q", "",
          "● assistant", "reply", "",
          "● assistant", "reply — done", ""]
    turns = [{"i": 0, "role": "user", "ts": "u0"},
             {"i": 3, "role": "assistant", "ts": "a1"},
             {"i": 6, "role": "assistant", "ts": "a2"}]
    final = _flatten_turns(_compact_turns(_transcript_turns(md)))
    assert final == ["❯ user", "q", "", "● assistant", "reply — done", ""]
    aligned = pane_live._align_turns_to_lines(final, md, turns, "claude")
    assert aligned == [{"i": 0, "role": "user", "ts": "u0"},
                       {"i": 3, "role": "assistant", "ts": "a2"}]   # the survivor's stamp


def test_align_fifo_order_stable_for_repeated_bodies():
    """Two identical replies far enough apart to NOT merge (scan-back bound): each keeps its own
    stamp, in order — the FIFO never hands the first turn the second's time."""
    md, turns = [], []
    for k in range(36):
        # zero-padded so no two bodies are prefix-compatible (the merge rule would otherwise
        # legitimately collapse "answer 10" into "answer 1" — not what this test is about)
        body = "same answer" if k in (0, 35) else f"answer {k:02d}"
        md += ["● assistant", body, ""]
        turns.append({"i": len(md) - 3, "role": "assistant", "ts": f"a{k}"})
    final = _flatten_turns(_compact_turns(_transcript_turns(md)))
    assert final == md                                       # nothing merged (too far apart)
    aligned = pane_live._align_turns_to_lines(final, md, turns, "claude")
    assert [t["ts"] for t in aligned] == [f"a{k}" for k in range(36)]


def test_align_grok_chrome_strip_still_keys():
    """grok's serve-time clean strips chrome lines out of assistant bodies (and drops chrome-only
    turns): the stamps are keyed AFTER the same strip, so a cleaned survivor keeps its stamp and
    a dropped turn can't shift the following turns' chips."""
    md = ["❯ user", "q", "",
          "● assistant", "real reply text", "Turn completed in 10s.", "",
          "● assistant", "Turn completed in 3s.", "",
          "❯ user", "next q", ""]
    turns = [{"i": 0, "role": "user", "ts": "u0"},
             {"i": 3, "role": "assistant", "ts": "a1"},
             {"i": 7, "role": "assistant", "ts": "a_chrome"},
             {"i": 10, "role": "user", "ts": "u2"}]
    stats = {}
    final = _grok_clean_convo(md, suppression_stats=stats)
    assert final == ["❯ user", "q", "", "● assistant", "real reply text", "", "❯ user", "next q", ""]
    assert stats == {"count": 1, "reasons": {"grok_chrome_turn_cleanup": 1}}
    aligned = pane_live._align_turns_to_lines(final, md, turns, "grok")
    assert aligned == [{"i": 0, "role": "user", "ts": "u0"},
                       {"i": 3, "role": "assistant", "ts": "a1"},   # chrome line stripped, kept its ts
                       {"i": 6, "role": "user", "ts": "u2"}]        # NOT shifted onto the dropped turn


def test_align_empty_and_unmatched_degrade_to_no_chip():
    assert pane_live._align_turns_to_lines([], ["❯ user"], [{"i": 0, "role": "user", "ts": "u"}], "claude") == []
    assert pane_live._align_turns_to_lines(["❯ user", "q"], ["❯ user", "q"], [], "claude") == []
    # a final turn with no stored counterpart simply gets no stamp (never a WRONG one)
    out = pane_live._align_turns_to_lines(["❯ user", "different", ""], ["❯ user", "q", ""],
                                          [{"i": 0, "role": "user", "ts": "u0"}], "claude")
    assert out == []


# --- provider turn ordering: pair by the durable ALIGNMENT, never by position --

def _roles_and_bodies(lines):
    out = []
    i = 0
    while i < len(lines):
        if lines[i] not in _MARK.values():
            i += 1
            continue
        role = "user" if lines[i] == _MARK["user"] else "assistant"
        j = i + 1
        while j < len(lines) and lines[j] not in _MARK.values():
            j += 1
        out.append((role, "\n".join(lines[i + 1:j]).strip()))
        i = j
    return out


def _provider_chat(pane, spec, start=0):
    """Build a provider-lane chat: spec = [(kind, text, when_offset, kwargs), ...] in WRITE order.

    kind "user" needs kwargs source/input_seq; kind "asst" needs turn_seq/uuid and the durable
    alignment (aligned_seq/aligned_source) exactly as the coordinator records it."""
    chat_id = None
    for kind, text, off, kw in spec:
        if kind == "user":
            res = store.append_user_message(pane, text, now=_t(off),
                                            session_started_at=pane["process_start_time"], **kw)
        else:
            res = store.append_provider_assistant_message(
                pane, text, provider="provider_opencode", turn_seq=kw["turn_seq"],
                record_uuids=[kw["uuid"]], now=_t(off),
                aligned_seq=kw.get("aligned_seq"), aligned_source=kw.get("aligned_source", ""))
        chat_id = res.get("chat_id") or chat_id
    return chat_id


def test_provider_alignment_is_durable_and_the_md_heading_keeps_its_bytes(chatdir):
    """The write half: the coordinator's matched ledger turn rides the identity SIDECAR; the
    section heading's provenance tag is byte-for-byte what it was before this card."""
    p = _pane(pane_id="PAL1", runtime="opencode", command="opencode")
    store.append_user_message(p, "hi", now=_t(10), source="direct_terminal", input_seq=1,
                              session_started_at=p["process_start_time"])
    res = store.append_provider_assistant_message(
        p, "hello there", provider="provider_opencode", turn_seq=0,
        record_uuids=["rec-0"], now=_t(12), aligned_seq=1, aligned_source="direct_terminal")
    assert res["appended"] is True
    assert store.provider_turn_alignment(res["chat_id"]) == {
        0: {"input_seq": 1, "input_source": "direct_terminal"}}
    text = store._find_chat_file(res["chat_id"]).read_text(encoding="utf-8")
    assert f"## {_label(12)} - assistant [provider_opencode#0]" in text
    assert "direct_terminal#1]" not in text.split("- assistant [", 1)[-1]   # no tag leak
    # a write WITHOUT alignment (legacy behaviour, an inherited-authorization write) stays
    # unaligned rather than guessed
    res2 = store.append_provider_assistant_message(
        p, "second reply", provider="provider_opencode", turn_seq=1,
        record_uuids=["rec-1"], now=_t(20))
    assert res2["appended"] is True
    assert 1 not in store.provider_turn_alignment(res["chat_id"])
    # … and the alignment SURVIVES an extend of the same turn (the sidecar entry only grows)
    res3 = store.extend_provider_assistant_message(
        p, "hello there, and more", provider="provider_opencode", turn_seq=0,
        record_uuids=["rec-0", "rec-0b"], previous_len=len("hello there"), now=_t(13))
    assert res3.get("appended") is True
    assert store.provider_turn_alignment(res["chat_id"])[0] == {
        "input_seq": 1, "input_source": "direct_terminal"}


def test_provider_missing_middle_reply_never_shifts_later_replies(chatdir, monkeypatch):
    """THE auditor's regression pin: user#1+reply, user#2 with NO reply, user#3+reply.

    The write order is already u1,a0,u2,u3,a1 — yet the POSITIONAL zip (run 2026-08-20_0001)
    served BANANA under 'who wrote Dune' and the third prompt BELOW its own reply. Pairing by
    the durable alignment keeps user#2 alone and reply#1 under ITS prompt, user#3."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="OMID", runtime="opencode", command="opencode")
    cid = _provider_chat(p, [
        ("user", "ping one", 10, {"source": "direct_terminal", "input_seq": 1}),
        ("asst", "pong", 12, {"turn_seq": 0, "uuid": "rec-0",
                              "aligned_seq": 1, "aligned_source": "direct_terminal"}),
        ("user", "who wrote Dune", 20, {"source": "direct_terminal", "input_seq": 2}),
        ("user", "reply with exactly the word BANANA", 30,
         {"source": "observatory_sendbox", "input_seq": 3}),
        ("asst", "BANANA", 32, {"turn_seq": 1, "uuid": "rec-1",
                                "aligned_seq": 3, "aligned_source": "observatory_sendbox"}),
    ])
    path = store._find_chat_file(cid)
    before = path.read_bytes()

    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="OMID", kind="opencode", screen="Welcome\n")
    d = _get(appmod, "/api/session_log/OMID?tail=4000&tools=0").json()
    assert _roles_and_bodies(d["lines"]) == [
        ("user", "ping one"), ("assistant", "pong"),
        ("user", "who wrote Dune"),                    # reply-less: renders alone, shifts nothing
        ("user", "reply with exactly the word BANANA"), ("assistant", "BANANA")]
    assert [t["role"] for t in d["turns"]] == ["user", "assistant", "user", "user", "assistant"]
    _assert_turns_sound(d["lines"], d["turns"])
    assert [t["ts"] for t in d["turns"]] == [_label(10), _label(12), _label(20),
                                             _label(30), _label(32)]
    assert d["suppressed_turns"] == 0 and d["suppression_reason"] == ""
    assert path.read_bytes() == before              # serving never rewrites the evidence


def test_provider_fast_follow_is_served_as_pairs_without_rewriting_store(chatdir, monkeypatch):
    """The operator's measured write shape is user,user,assistant,assistant; the view pairs by
    the recorded alignment. Both identical short replies survive, an impossible pre-prompt reply
    stamp is clamped only in the served metadata, and the .md stays byte-for-byte unchanged."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="OFAST", runtime="opencode", command="opencode")
    cid = _provider_chat(p, [
        ("user", "hi", 10, {"source": "direct_terminal", "input_seq": 1}),
        ("user", "how are you doing", 35, {"source": "observatory_sendbox", "input_seq": 2}),
        ("asst", "ok", 8, {"turn_seq": 0, "uuid": "reply-zero",
                           "aligned_seq": 1, "aligned_source": "direct_terminal"}),
        ("asst", "ok", 36, {"turn_seq": 1, "uuid": "reply-one",
                            "aligned_seq": 2, "aligned_source": "observatory_sendbox"}),
    ])
    path = store._find_chat_file(cid)
    before = path.read_bytes()
    raw_lines, raw_turns = store.conversation_markers_with_turns(cid)
    assert [role for role, _ in _roles_and_bodies(raw_lines)] == [
        "user", "user", "assistant", "assistant"]      # the durable append order, untouched
    assert raw_turns[2]["ts"] == _label(8)             # durable evidence is not rewritten

    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="OFAST", kind="opencode", screen="Welcome\n")
    d = _get(appmod, "/api/session_log/OFAST?tail=4000&tools=0").json()
    assert _roles_and_bodies(d["lines"]) == [
        ("user", "hi"), ("assistant", "ok"),
        ("user", "how are you doing"), ("assistant", "ok")]
    assert [turn["role"] for turn in d["turns"]] == ["user", "assistant", "user", "assistant"]
    assert [turn["ts"] for turn in d["turns"] if turn["role"] == "user"] == [
        _label(10), _label(35)]
    assert d["turns"][1]["ts"] == d["turns"][0]["ts"]  # never displayed before its prompt
    assert d["turns"][3]["ts"] == _label(36)
    assert d["suppressed_turns"] == 0 and d["suppression_reason"] == ""
    assert path.read_bytes() == before                  # GET/reordering never rewrites history


def test_provider_normal_interleaving_is_byte_identical_and_repeats_stay_distinct():
    """The neutrality pin: an already paired provider stream is returned exactly unchanged —
    the ORIGINAL objects, so every normal lane is provably untouched."""
    lines = ["❯ user", "one", "", "● assistant", "same", "",
             "❯ user", "two", "", "● assistant", "same", ""]
    turns = [
        {"i": 0, "role": "user", "ts": "2026-08-20 10:00:00 Europe/Athens",
         "source": "direct_terminal", "input_seq": 4},
        {"i": 3, "role": "assistant", "ts": "2026-08-20 10:00:01 Europe/Athens",
         "source": "provider_opencode", "input_seq": 0},
        {"i": 6, "role": "user", "ts": "2026-08-20 10:00:02 Europe/Athens",
         "source": "observatory_sendbox", "input_seq": 5},
        {"i": 9, "role": "assistant", "ts": "2026-08-20 10:00:03 Europe/Athens",
         "source": "provider_opencode", "input_seq": 1},
    ]
    alignment = {0: {"input_seq": 4, "input_source": "direct_terminal"},
                 1: {"input_seq": 5, "input_source": "observatory_sendbox"}}
    ordered_lines, ordered_turns = pane_live._order_provider_conversation(
        lines, turns, alignment)
    assert ordered_lines is lines and ordered_turns is turns
    assert _roles_and_bodies(ordered_lines).count(("assistant", "same")) == 2


def test_provider_ordering_falls_back_to_durable_order_on_any_doubt():
    """No identity map, no guessing: each under-identified shape stays in append order."""
    lines = ["❯ user", "one", "", "● assistant", "a0", "",
             "❯ user", "two", "", "● assistant", "a1", ""]
    turns = [
        {"i": 0, "role": "user", "ts": "u1", "source": "direct_terminal", "input_seq": 1},
        {"i": 3, "role": "assistant", "ts": "a0", "source": "provider_opencode", "input_seq": 0},
        {"i": 6, "role": "user", "ts": "u2", "source": "direct_terminal", "input_seq": 2},
        {"i": 9, "role": "assistant", "ts": "a1", "source": "provider_opencode", "input_seq": 1},
    ]
    good = {0: {"input_seq": 1, "input_source": "direct_terminal"},
            1: {"input_seq": 2, "input_source": "direct_terminal"}}
    # sanity: the fully identified stream IS ordered (same order here → same objects back)
    assert pane_live._order_provider_conversation(lines, turns, good) == (lines, turns)
    untouched = [
        {},                                                            # no alignment recorded
        {0: {"input_seq": 1, "input_source": "direct_terminal"}},      # one reply unaligned
        {**good, 1: {"input_seq": 99, "input_source": "direct_terminal"}},   # prompt not served
        {0: {"input_seq": 1, "input_source": "direct_terminal"},
         1: {"input_seq": 1, "input_source": "direct_terminal"}},      # two replies, one prompt
        {0: {"input_seq": 1, "input_source": "observatory_sendbox"},   # door contradicts section
         1: {"input_seq": 2, "input_source": "direct_terminal"}},
    ]
    for alignment in untouched:
        assert pane_live._order_provider_conversation(lines, turns, alignment) == (lines, turns)
    # and a turn with NO durable identity at all (a legacy/source-less section) is untouchable
    legacy = [dict(t) for t in turns]
    legacy[1] = {"i": 3, "role": "assistant", "ts": "a0"}
    assert pane_live._order_provider_conversation(lines, legacy, good) == (lines, legacy)


def test_provider_ordering_never_reinterprets_screen_turn_pos():
    """The store's turn_pos defence owns screen re-presentations; the read side never guesses.

    This is the store.py stale-representation case: an old screen turn can be re-presented below
    newer turns with a new position. Without durable ``provider_*#seq`` identity, even the
    suspicious two-user/two-reply shape must remain byte-identical instead of being re-paired by
    write position or text."""
    lines = ["❯ user", "one", "", "❯ user", "two", "",
             "● assistant", "older repaint", "", "● assistant", "new reply", ""]
    turns = [
        {"i": 0, "role": "user", "ts": "u1", "source": "direct_terminal", "input_seq": 1},
        {"i": 3, "role": "user", "ts": "u2", "source": "direct_terminal", "input_seq": 2},
        {"i": 6, "role": "assistant", "ts": "a1", "source": "kimi", "input_seq": 1},
        {"i": 9, "role": "assistant", "ts": "a2", "source": "kimi", "input_seq": 2},
    ]
    assert pane_live._order_provider_conversation(lines, turns, {}) == (lines, turns)
    assert pane_live._order_provider_conversation(
        lines, turns, {1: {"input_seq": 1, "input_source": "direct_terminal"},
                       2: {"input_seq": 2, "input_source": "direct_terminal"}}) == (lines, turns)


# --- /api/session_log: the .md lane carries turns; PTY lanes omit them ---------

def test_session_log_md_lane_carries_turns(chatdir, monkeypatch):
    appmod = importlib.import_module("app")
    p = _pane(pane_id="T1", runtime="claude", command="claude")
    cid = _mk_chat(p, [("user", "hi"), ("assistant", "reply one"),
                       ("user", "and another"), ("assistant", "reply two")])
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="T1", kind="claude", screen="⏺ Welcome\n")

    d = _get(appmod, "/api/session_log/T1?tail=4000&tools=0").json()
    assert d["source"] == "claude"
    lines, turns = d["lines"], d["turns"]
    # counts match the marker count, indices point at exactly the marker lines
    markers = [i for i, ln in enumerate(lines) if ln in _MARK.values()]
    assert [t["i"] for t in turns] == markers
    _assert_turns_sound(lines, turns)
    assert [t["role"] for t in turns] == ["user", "assistant", "user", "assistant"]
    # user times are the REAL send-box stamps; all equal the durable .md's sections
    assert turns[0]["ts"] == _label(0) and turns[2]["ts"] == _label(10)
    detail = [t["when"] for t in store.read_chat(cid)["turns_detail"]]
    assert [t["ts"] for t in turns] == detail


def test_session_log_pty_lane_omits_turns(chatdir, monkeypatch):
    """A pane-driven pane (no send-box chat) keeps the faithful PTY parse — no stored stamps, so
    the ``turns`` key is omitted entirely (the UI renders no chips, never a guessed time)."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(store, "resolve_pane",
                        lambda sid: _pane(pane_id=sid, runtime="kimi", command="kimi"))
    _patch_live_pane(appmod, monkeypatch, addr="K0", kind="kimi",
                     screen="✦ hi\n\n● reply one\n")

    d = _get(appmod, "/api/session_log/K0?tail=4000&tools=0").json()
    assert d["source"] == "kimi"
    assert d["lines"]                                        # the PTY parse still serves
    assert "turns" not in d


def test_session_log_tail_reindexes_turns(chatdir, monkeypatch):
    """?tail= cuts lines from the FRONT — the stamps must shift with them (same one-place rule
    as the store-level cap), or every chip would slide off its turn."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="T2", runtime="claude", command="claude")
    _mk_chat(p, [("user", "hi"), ("assistant", "reply one\nwith lines"),
                 ("user", "again"), ("assistant", "answer\nmore\nlines")])
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="T2", kind="claude", screen="⏺ Welcome\n")

    full = _get(appmod, "/api/session_log/T2?tools=0").json()
    full_lines, full_turns = full["lines"], full["turns"]
    tail_n = len(full_lines) - 3                               # cut 3 lines off the front
    d = _get(appmod, f"/api/session_log/T2?tail={tail_n}&tools=0").json()
    assert d["lines"] == full_lines[-tail_n:]
    cut = len(full_lines) - len(d["lines"])
    expected = [{**t, "i": t["i"] - cut} for t in full_turns if t["i"] >= cut]
    assert d["turns"] == expected
    _assert_turns_sound(d["lines"], d["turns"])
    markers = [i for i, ln in enumerate(d["lines"]) if ln in _MARK.values()]
    assert [t["i"] for t in d["turns"]] == markers


# --- /recordings/{sid}: server-rendered chips on the conversation view ---------

_AGY_RAW = ["> RAW ONLY ECHO ZZ", "", "  a raw reply", "", ">", "? for shortcuts"]


def test_recording_conversation_view_renders_time_chips(chatdir, recdir, monkeypatch):
    appmod = importlib.import_module("app")
    p = _pane(pane_id="RC1", runtime="antigravity", command="agy", pid=999, start=1.0)
    cid = _mk_chat(p, [("user", "hello from send box"), ("assistant", "a clean reply")])
    _seed_recording("RC1", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)

    r = _get(appmod, "/recordings/RC1")
    assert r.status_code == 200
    assert "Conversation view (whole chat)" in r.text
    # the chips ride the marker lines: short clock inline, the full stamp on hover (title)
    assert f'❯ user <span class="rec-chip" title="{_label(0)}">{_label(0).split()[1]}</span>' in r.text
    assert f'● assistant <span class="rec-chip" title="{_label(5)}">{_label(5).split()[1]}</span>' in r.text
    # the marker-line TEXT stream itself is byte-identical to the plain feed
    body = _rec_body(r.text)
    assert body.rstrip("\n") == "\n".join(store.conversation_markers(cid)).rstrip("\n")


def test_recording_raw_replay_has_no_chips(chatdir, recdir, monkeypatch):
    """Raw-replay path unchanged: no stamps exist there, so no chips render — and ?view=raw
    keeps the byte-identical replay even when a send-box chat maps."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="RC2", runtime="antigravity", command="agy", pid=999, start=1.0)
    _mk_chat(p, [("user", "hello from send box"), ("assistant", "a clean reply")])
    _seed_recording("RC2", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)

    r = _get(appmod, "/recordings/RC2?view=raw")
    assert r.status_code == 200
    assert "Raw replay (pane-driven)" in r.text
    assert 'class="rec-chip"' not in r.text                  # no chip SPANS (the CSS rule stays)
    parsed = recordings_mod._parse_recorded(_AGY_RAW, "antigravity", True)
    expected = "\n".join(parsed) if parsed else "\n".join(_AGY_RAW)
    assert _rec_body(r.text) == expected                       # byte-identical to before


def test_recording_conversation_view_pairs_provider_replies_like_session_log(
        chatdir, recdir, monkeypatch):
    """The recordings conversation view is the SAME feed as /api/session_log: the measured
    fast-follow write shape (user,user,assistant,assistant) must render PAIRED there too —
    a reply drawn below the next prompt with an EARLIER chip is the defect this card kills,
    on this surface exactly as on the live Conversation. Same durable alignment, same
    all-or-nothing posture, .md bytes untouched."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="RFF", runtime="opencode", command="opencode", pid=999, start=1.0)
    cid = _provider_chat(p, [
        ("user", "hi", 10, {"source": "direct_terminal", "input_seq": 1}),
        ("user", "how are you doing", 35, {"source": "observatory_sendbox", "input_seq": 2}),
        ("asst", "ok", 8, {"turn_seq": 0, "uuid": "reply-zero",
                           "aligned_seq": 1, "aligned_source": "direct_terminal"}),
        ("asst", "ok", 36, {"turn_seq": 1, "uuid": "reply-one",
                            "aligned_seq": 2, "aligned_source": "observatory_sendbox"}),
    ])
    path = store._find_chat_file(cid)
    before = path.read_bytes()
    raw_lines, _ = store.conversation_markers_with_turns(cid)
    assert [role for role, _ in _roles_and_bodies(raw_lines)] == [
        "user", "user", "assistant", "assistant"]      # the durable append order, untouched
    _seed_recording("RFF", ["opencode banner", "", ">"], kind="opencode",
                    pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)

    r = _get(appmod, "/recordings/RFF")
    assert r.status_code == 200
    assert "Conversation view (whole chat)" in r.text
    body = _rec_body(r.text)
    assert _roles_and_bodies(body.split("\n")) == [
        ("user", "hi"), ("assistant", "ok"),
        ("user", "how are you doing"), ("assistant", "ok")]
    # the chips ride the PAIRED order, and a reply never shows a chip older than its prompt
    chips = [
        f'❯ user <span class="rec-chip" title="{_label(10)}">{_label(10).split()[1]}</span>',
        f'● assistant <span class="rec-chip" title="{_label(10)}">{_label(10).split()[1]}</span>',
        f'❯ user <span class="rec-chip" title="{_label(35)}">{_label(35).split()[1]}</span>',
        f'● assistant <span class="rec-chip" title="{_label(36)}">{_label(36).split()[1]}</span>',
    ]
    at = [r.text.index(chip) for chip in chips]
    assert at == sorted(at)                            # rendered top to bottom, in time order
    assert path.read_bytes() == before                 # serving never rewrites the evidence


def test_recording_conversation_view_keeps_durable_order_on_any_doubt(
        chatdir, recdir, monkeypatch):
    """The fallback half on this surface: a provider stream whose replies carry NO recorded
    alignment (legacy/inherited writes) renders in durable append order — never re-paired by
    position or text, byte-identical to the pre-pairing feed."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="RUX", runtime="opencode", command="opencode", pid=999, start=1.0)
    cid = _provider_chat(p, [
        ("user", "hi", 10, {"source": "direct_terminal", "input_seq": 1}),
        ("user", "how are you doing", 35, {"source": "observatory_sendbox", "input_seq": 2}),
        ("asst", "ok", 8, {"turn_seq": 0, "uuid": "reply-zero"}),
        ("asst", "ok", 36, {"turn_seq": 1, "uuid": "reply-one"}),
    ])
    assert store.provider_turn_alignment(cid) == {}    # nothing durable to pair by
    _seed_recording("RUX", ["opencode banner", "", ">"], kind="opencode",
                    pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)

    r = _get(appmod, "/recordings/RUX")
    assert r.status_code == 200
    assert "Conversation view (whole chat)" in r.text
    body = _rec_body(r.text)
    assert [role for role, _ in _roles_and_bodies(body.split("\n"))] == [
        "user", "user", "assistant", "assistant"]      # append order, exactly as stored
    assert body.rstrip("\n") == "\n".join(store.conversation_markers(cid)).rstrip("\n")


def test_chip_time_helper():
    assert recordings_mod._chip_time("2026-07-24 13:27:50 Europe/Athens") == "13:27:50"
    assert recordings_mod._chip_time("2026-07-24 13:27:50 UTC") == "13:27:50"
    assert recordings_mod._chip_time("garbage") == "garbage"
    assert recordings_mod._chip_time("") == ""
