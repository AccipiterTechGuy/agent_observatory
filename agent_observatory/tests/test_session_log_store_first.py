"""STORE-FIRST Conversation view (train 2026-07-31_0005) — the regression pins.

The defect, measured live: ``GET /api/session_log/<addr>`` re-derived the Conversation from the
live screen on every poll — the colour ring re-render for claude/opencode, the live PTY parse
winning over a DEFERRED store for kimi — even when the pane had a complete, accumulated
chat-history store on disk. The view flapped (a repaint-heavy pane swung 4 -> 185 lines between
polls seconds apart), never showed the scrolled-off early turns, and burned CPU re-parsing the
screen (or the whole multi-MB store) on every poll.

Pinned here, at the real endpoint (httpx ASGI, ptyd faked the way test_single_source_views does):

  * a pane WITH a store serves the STORE — every turn, the first included — for grok and kimi
    (kimi even when the live parse has content: the old deferral is gone) and for claude EVEN
    WHEN the colour lane would have output (store beats the screen, always);
  * repeated polls return a STABLE, non-decreasing transcript that grows when the store grows;
  * the payload names its provenance: a store serve sets ``path`` to the .md and carries the
    ``turns`` stamps; a screen fallback sets neither;
  * a fresh pane with NO store still renders via the screen fallback (never a blank panel);
  * the unchanged-file skip: a second poll over an unchanged store does ZERO file re-reads
    (one stat gate), and a grown store is re-read exactly once;
  * the bounded tail read: serving the last N lines of a multi-hundred-KB store reads only a
    tail window of the file, never the whole thing.
"""
from __future__ import annotations

import asyncio
import importlib
import json
from datetime import datetime, timedelta, timezone

import pytest

from observatory import config

store = importlib.import_module("chat_history.store")
pane_live_mod = importlib.import_module("api.pane_live")

_T0 = datetime(2026, 7, 31, 12, 0, 0, tzinfo=timezone.utc)


def _t(secs):
    return _T0 + timedelta(seconds=secs)


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", False)  # read-path: never write
    store._DEDUP_CACHE.clear()
    pane_live_mod._CONVO_CACHE.clear()
    pane_live_mod._RESP_BODY_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()
    pane_live_mod._CONVO_CACHE.clear()
    pane_live_mod._RESP_BODY_CACHE.clear()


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


def _pane(pane_id, runtime, command, pid=4242, start=1.0):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid, "process_start_time": start,
            "runtime": runtime, "command": command, "cwd": "/tmp/ws"}


def _mk_chat(pane, turns):
    """turns: [(role, text), ...] — a PANE-DRIVEN chat (not send-box), so the store-first
    precedence is proven on its own, not via the send-box widening."""
    for i, (role, text) in enumerate(turns):
        if role == "user":
            store.append_user_message(pane, text, now=_t(i * 5), from_sendbox=False)
        else:
            store.append_assistant_message(pane, text, now=_t(i * 5 + 1))
    return store.lookup_chat_id(pane)


def _drive(appmod, monkeypatch, *, addr, kind, screen, pane):
    """Fake a LIVE pane of `kind` and GET its Conversation (prose tab)."""
    from observatory import pane_cache
    pane_cache.SESSIONLOG.clear()
    monkeypatch.setattr(pane_cache, "pane_sig", lambda a: None)     # no build gate -> always builds
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": addr, "pane_id": addr, "command": kind}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (4242, kind))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: pane)
    return _get(appmod, f"/api/session_log/{addr}?tail=4000&tools=0").json()


def _turn_texts(lines, role):
    """The texts of one role out of a marker stream."""
    mark = "❯ user" if role == "user" else "● assistant"
    out, cur, buf = [], None, []
    for ln in list(lines) + [mark]:
        if ln in ("❯ user", "● assistant"):
            if cur == mark:
                text = "\n".join(buf).strip()
                if text:
                    out.append(text)
            cur = ln
            buf = []
        elif cur == mark:
            buf.append(ln)
    return out


# --- the store wins, for every history kind -----------------------------------

def test_grok_store_served_in_full_first_turn_included(chatdir, monkeypatch):
    """THE card: a grok pane's view is ALL the store's turns — not the on-screen fragment.
    The live screen shows only the LAST exchange; every earlier turn (the first above all —
    the one that always used to be missing) comes back."""
    appmod = importlib.import_module("app")
    p = _pane("G1", "grok", "grok")
    turns = [("user", "first question ever"), ("assistant", "first answer"),
             ("user", "second question"), ("assistant", "second answer"),
             ("user", "third question"), ("assistant", "third answer settled")]
    cid = _mk_chat(p, turns)
    d = _drive(appmod, monkeypatch, addr="G1", kind="grok", pane=p,
               screen="❯ third question\n\n● third answer settled\n")   # screen holds only the tail
    assert d["source"] == "grok"
    assert _turn_texts(d["lines"], "user") == ["first question ever", "second question",
                                               "third question"]
    assert "first answer" in d["lines"] and "second answer" in d["lines"]
    # provenance: the store file is named, and the "when said" stamps ride along
    assert d["path"] and d["path"].endswith(f"{cid}.md")
    assert [t["role"] for t in d["turns"]] == ["user", "assistant"] * 3
    assert all(t["ts"] for t in d["turns"])


def test_kimi_store_wins_over_nonempty_live_parse(chatdir, monkeypatch):
    """The old DEFERRAL is gone: kimi's live parse used to win whenever non-empty (the pane only
    looked fine because kimi's screen mostly appends). Now the store wins outright — a scrolled-off
    first turn is served even while the live parse holds a full screen."""
    appmod = importlib.import_module("app")
    p = _pane("K1", "kimi", "kimi")
    _mk_chat(p, [("user", "scrolled off question"), ("assistant", "scrolled off answer"),
                 ("user", "latest question"), ("assistant", "latest answer")])
    d = _drive(appmod, monkeypatch, addr="K1", kind="kimi", pane=p,
               screen="✦ latest question\n\n● latest answer\n")
    assert d["source"] == "kimi"
    assert _turn_texts(d["lines"], "user") == ["scrolled off question", "latest question"]
    assert d["path"] and d["turns"]


def test_claude_store_wins_even_when_colour_has_output(chatdir, monkeypatch):
    """Claude's lane used to re-render the raw ring by COLOUR on every poll (the ~0.26s pyte
    render) and serve that instead of the store. Store-first kills the re-derivation whenever the
    store holds a settled turn — proven by arming the colour lane with a sentinel that must lose."""
    appmod = importlib.import_module("app")
    p = _pane("C9", "claude", "claude")
    _mk_chat(p, [("user", "stored question"), ("assistant", "stored answer")])
    monkeypatch.setattr(pane_live_mod, "_live_colour_convo",
                        lambda a, k: ["❯ user", "COLOUR_SENTINEL", ""])
    d = _drive(appmod, monkeypatch, addr="C9", kind="claude", pane=p, screen="⏺ working…\n")
    assert d["source"] == "claude"
    assert "stored answer" in d["lines"]
    assert "COLOUR_SENTINEL" not in "\n".join(d["lines"])
    assert d["path"] and d["turns"]


def test_store_view_keeps_the_live_eight_turn_provider_repeat_shape(chatdir, monkeypatch):
    """The card's measured OpenCode fixture at the real endpoint: four durable prompts and four
    provider replies, with ``hey`` repeated under distinct provider ids. All eight stay ordered,
    and a healthy no-suppression payload says exactly that."""
    appmod = importlib.import_module("app")
    p = _pane("O8", "opencode", "opencode")
    sequence = [
        ("user", "hi", "observatory_sendbox", 1),
        ("assistant", "hey", "provider_opencode", 0),
        ("user", "tell me a long story about a lighthouse", "observatory_sendbox", 2),
        ("assistant", "the keeper story", "provider_opencode", 1),
        ("user", "hi", "direct_terminal", 3),
        ("assistant", "hey", "provider_opencode", 2),
        ("user", "tell me a long story about a lighthouse", "direct_terminal", 4),
        ("assistant", "the three o'clock story", "provider_opencode", 3),
    ]
    for i, (role, text, source, seq) in enumerate(sequence):
        if role == "user":
            result = store.append_user_message(
                p, text, now=_t(i * 5), source=source, input_seq=seq,
                session_started_at=p["process_start_time"])
        else:
            result = store.append_provider_assistant_message(
                p, text, provider=source, turn_seq=seq,
                record_uuids=[f"record-{seq}"], now=_t(i * 5))
        assert result["appended"] is True
    monkeypatch.setattr(pane_live_mod, "_provider_source_info", lambda _addr: {
        "requested_source": "provider", "effective_source": "provider", "fallback_reason": ""})
    d = _drive(appmod, monkeypatch, addr="O8", kind="opencode", pane=p, screen="")
    assert d["effective_source"] == "provider" and d["fallback_reason"] == ""
    assert _turn_texts(d["lines"], "user") == [
        "hi", "tell me a long story about a lighthouse",
        "hi", "tell me a long story about a lighthouse"]
    assert _turn_texts(d["lines"], "assistant") == [
        "hey", "the keeper story", "hey", "the three o'clock story"]
    assert len(d["turns"]) == 8
    assert [(turn.get("source"), turn.get("input_seq")) for turn in d["turns"][1::2]] == [
        ("provider_opencode", 0), ("provider_opencode", 1),
        ("provider_opencode", 2), ("provider_opencode", 3)]
    assert d["suppressed_turns"] == 0 and d["suppression_reason"] == ""


def test_store_view_surfaces_screen_repaint_compaction(chatdir, monkeypatch):
    """The original protection remains connected to the HTTP surface: two whitespace-compatible
    screen renders under one prompt serve once, with the suppression visible instead of silent."""
    appmod = importlib.import_module("app")
    p = _pane("G8", "grok", "grok")
    assert store.append_user_message(p, "one prompt", now=_t(0))["appended"] is True
    assert store.append_assistant_message(p, "same reply", now=_t(1), source="grok")[
        "appended"] is True
    assert store.append_assistant_message(p, "same   reply", now=_t(2), source="grok")[
        "appended"] is True
    d = _drive(appmod, monkeypatch, addr="G8", kind="grok", pane=p, screen="")
    assert len(_turn_texts(d["lines"], "assistant")) == 1
    assert d["suppressed_turns"] == 1
    assert d["suppression_reason"] == "repaint_compaction:1"


def test_store_view_surfaces_marker_prefix_repaint_compaction(chatdir, monkeypatch):
    """A prefix repaint is folded before pane_live's generic compactor. The real endpoint must
    still disclose that the three stored sections became two served turns."""
    appmod = importlib.import_module("app")
    p = _pane("G9", "grok", "grok")
    assert store.append_user_message(p, "one prompt", now=_t(0))["appended"] is True
    assert store.append_assistant_message(p, "answer", now=_t(1), source="grok")[
        "appended"] is True
    assert store.append_assistant_message(p, "answer extended", now=_t(2), source="grok")[
        "appended"] is True
    rec = store.read_chat(store.lookup_chat_id(p))
    assert [(turn["role"], turn["text"]) for turn in rec["turns_detail"]] == [
        ("user", "one prompt"), ("assistant", "answer"),
        ("assistant", "answer extended")]

    d = _drive(appmod, monkeypatch, addr="G9", kind="grok", pane=p, screen="")
    assert _turn_texts(d["lines"], "assistant") == ["answer extended"]
    assert d["suppressed_turns"] == 1
    assert d["suppression_reason"] == "repaint_compaction:1"
    # The unchanged-file cache must carry the same disclosure; a later poll cannot turn a visible
    # suppression silent merely because the store did not need re-parsing.
    again = _drive(appmod, monkeypatch, addr="G9", kind="grok", pane=p, screen="")
    assert again["suppressed_turns"] == 1
    assert again["suppression_reason"] == "repaint_compaction:1"


def test_store_view_surfaces_status_only_turn_cleanup(chatdir, monkeypatch):
    """The auditor's exact pre-marker repro: a complete stored assistant section made entirely of
    status chrome disappears from the lines, but never from the payload's suppression accounting."""
    appmod = importlib.import_module("app")
    p = _pane("PS", "opencode", "opencode")
    assert store.append_user_message(p, "one prompt", now=_t(0))["appended"] is True
    assert store.append_assistant_message(
        p, "✻ Crunched for 1s", now=_t(1), source="opencode")["appended"] is True
    rec = store.read_chat(store.lookup_chat_id(p))
    assert [(turn["role"], turn["text"]) for turn in rec["turns_detail"]] == [
        ("user", "one prompt"), ("assistant", "✻ Crunched for 1s")]

    cold = _drive(appmod, monkeypatch, addr="PS", kind="opencode", pane=p, screen="")
    assert _turn_texts(cold["lines"], "user") == ["one prompt"]
    assert _turn_texts(cold["lines"], "assistant") == []
    assert cold["suppressed_turns"] == 1
    assert cold["suppression_reason"] == "status_turn_cleanup:1"
    cached = _drive(appmod, monkeypatch, addr="PS", kind="opencode", pane=p, screen="")
    assert cached["suppressed_turns"] == 1
    assert cached["suppression_reason"] == "status_turn_cleanup:1"

    # Even when cleanup removes the store's ONLY turn, the request remains a store serve and
    # returns the disclosure instead of falling through to an unrelated live-screen fallback.
    only = _pane("PS-only", "opencode", "opencode")
    assert store.append_assistant_message(
        only, "✻ Crunched for 1s", now=_t(2), source="opencode")["appended"] is True
    empty = _drive(appmod, monkeypatch, addr="PS-only", kind="opencode", pane=only, screen="")
    assert empty["source"] == "opencode" and empty["lines"] == []
    assert empty["suppressed_turns"] == 1
    assert empty["suppression_reason"] == "status_turn_cleanup:1"


@pytest.mark.parametrize(("kind", "chrome", "reason"), [
    ("grok", "Turn completed in 3s.", "grok_chrome_turn_cleanup:1"),
    ("antigravity", "Antigravity CLI 1.2.3", "antigravity_chrome_turn_cleanup:1"),
])
def test_store_view_surfaces_kind_chrome_turn_cleanup(
        chatdir, monkeypatch, kind, chrome, reason):
    """Kind-specific serve cleaners also report a whole stored assistant turn on cold and cached
    reads; stripping one chrome line from an otherwise real reply is not counted as turn loss."""
    appmod = importlib.import_module("app")
    pane_id = f"C-{kind}"
    p = _pane(pane_id, kind, kind)
    assert store.append_user_message(p, "one prompt", now=_t(0))["appended"] is True
    assert store.append_assistant_message(
        p, chrome, now=_t(1), source=kind)["appended"] is True
    rec = store.read_chat(store.lookup_chat_id(p))
    assert [(turn["role"], turn["text"]) for turn in rec["turns_detail"]] == [
        ("user", "one prompt"), ("assistant", chrome)]

    cold = _drive(appmod, monkeypatch, addr=pane_id, kind=kind, pane=p, screen="")
    assert _turn_texts(cold["lines"], "user") == ["one prompt"]
    assert _turn_texts(cold["lines"], "assistant") == []
    assert cold["suppressed_turns"] == 1
    assert cold["suppression_reason"] == reason
    cached = _drive(appmod, monkeypatch, addr=pane_id, kind=kind, pane=p, screen="")
    assert cached["suppressed_turns"] == 1
    assert cached["suppression_reason"] == reason


def test_marker_feed_never_prefix_collapses_distinct_provider_ids(chatdir):
    """The marker builder has an earlier streaming-prefix fold, before pane_live compaction. Its
    provenance shield must be equally strict or a prefix-shaped genuine provider reply could be
    deleted before the fixed serve compactor ever sees it."""
    p = _pane("O9", "opencode", "opencode")
    assert store.append_user_message(
        p, "one prompt", source="observatory_sendbox", input_seq=1,
        session_started_at=p["process_start_time"])["appended"] is True
    for seq, text in enumerate(("answer", "answer extended")):
        assert store.append_provider_assistant_message(
            p, text, provider="provider_opencode", turn_seq=seq,
            record_uuids=[f"prefix-record-{seq}"], now=_t(seq + 1))["appended"] is True
    stats = {}
    lines, turns = store.conversation_markers_with_turns(
        store.lookup_chat_id(p), suppression_stats=stats)
    assert _turn_texts(lines, "assistant") == ["answer", "answer extended"]
    assert [(turn.get("source"), turn.get("input_seq")) for turn in turns[1:]] == [
        ("provider_opencode", 0), ("provider_opencode", 1)]
    assert stats == {}


# --- stability across polls ----------------------------------------------------

def test_repeated_polls_stable_then_non_decreasing(chatdir, monkeypatch):
    """The 4 -> 185 flap is gone: identical polls return the IDENTICAL transcript, and a store
    append grows it monotonically (never reshapes what was already served)."""
    appmod = importlib.import_module("app")
    p = _pane("G2", "grok", "grok")
    _mk_chat(p, [("user", "q one"), ("assistant", "a one")])
    _drive(appmod, monkeypatch, addr="G2", kind="grok", pane=p, screen="❯ q one\n\n● a one\n")
    first = _get(appmod, "/api/session_log/G2?tail=4000&tools=0").json()
    second = _get(appmod, "/api/session_log/G2?tail=4000&tools=0").json()
    assert first["lines"] == second["lines"]           # stable, byte-for-byte
    assert first["lines"]                              # non-empty
    store.append_user_message(p, "q two", now=_t(100), from_sendbox=False)
    store.append_assistant_message(p, "a two", now=_t(101))
    third = _get(appmod, "/api/session_log/G2?tail=4000&tools=0").json()
    assert len(third["lines"]) >= len(first["lines"])  # non-decreasing
    assert third["lines"][:len(first["lines"])] == first["lines"]   # the settled prefix is untouched
    assert _turn_texts(third["lines"], "user") == ["q one", "q two"]


# --- the serialised-body cache (idle-CPU rework) --------------------------------

def test_body_cache_hit_serves_identical_bytes_and_a_store_append_busts_it(chatdir, monkeypatch):
    """The 1.6s page poll re-serialised the same 4000-line tail every time — the idle-CPU
    residual on multi-MB stores. The body cache (keyed by the full SESSIONLOG key + tail) must
    serve the SECOND identical poll without re-serialising (a JSONResponse construction count
    proves the hit), byte-identical — and a store append (the chat_sig half of the key changes)
    MUST bust it: the new turn shows on the very next poll."""
    appmod = importlib.import_module("app")
    from observatory import pane_cache
    p = _pane("G4", "grok", "grok")
    _mk_chat(p, [("user", "q one"), ("assistant", "a one")])
    pane_cache.SESSIONLOG.clear()
    pane_live_mod._RESP_BODY_CACHE.clear()
    monkeypatch.setattr(pane_cache, "pane_sig", lambda a: ("idle", 0))   # a genuinely idle pane
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "❯ q one\n\n● a one\n")
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": "G4", "pane_id": "G4", "command": "grok"}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (4242, "grok"))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    builds = {"n": 0}
    real_jr = pane_live_mod.JSONResponse
    monkeypatch.setattr(pane_live_mod, "JSONResponse",
                        lambda *a, **k: (builds.__setitem__("n", builds["n"] + 1),
                                         real_jr(*a, **k))[1])
    r1 = _get(appmod, "/api/session_log/G4?tail=4000&tools=0")
    r2 = _get(appmod, "/api/session_log/G4?tail=4000&tools=0")
    assert builds["n"] == 1                       # second poll: serialised-body cache hit
    assert r1.content == r2.content               # byte-identical
    store.append_assistant_message(p, "a two", now=_t(50))
    r3 = _get(appmod, "/api/session_log/G4?tail=4000&tools=0")
    assert builds["n"] == 2                       # chat_sig moved -> cache busted, re-serialised
    assert "a two" in r3.text                     # never stale
    pane_live_mod._RESP_BODY_CACHE.clear()


# --- the screen fallback stays, honestly tagged --------------------------------

def test_fresh_pane_without_store_uses_the_screen_fallback(chatdir, monkeypatch):
    """A pane with NO store yet must still render — the existing capture/PTY lane, tagged by its
    own source and carrying NO store provenance (path/turns absent): a regression to
    screen-serving is visible in the payload, never silent."""
    appmod = importlib.import_module("app")
    p = _pane("K2", "kimi", "kimi")            # never minted a chat -> lookup misses
    d = _drive(appmod, monkeypatch, addr="K2", kind="kimi", pane=p,
               screen="✦ typed here\n\n● live reply\n")
    assert d["source"] == "kimi"               # the PTY parse lane, honestly its own kind
    assert "live reply" in d["lines"]
    assert d["path"] is None and "turns" not in d


def test_brand_new_pane_with_empty_screen_is_pending(chatdir, monkeypatch):
    """The just-spawned case: no store AND nothing parseable on the screen -> the clean 'pending'
    placeholder (the client renders its waiting state), never a raw chrome dump."""
    appmod = importlib.import_module("app")
    p = _pane("K3", "kimi", "kimi")
    d = _drive(appmod, monkeypatch, addr="K3", kind="kimi", pane=p, screen="")
    assert d["source"] == "pending"
    assert d["lines"] == []


# --- the perf gates -------------------------------------------------------------

def test_unchanged_store_is_not_re_read(chatdir, monkeypatch):
    """The unchanged-file skip: with the build gate forced OFF (pane_sig None), a second poll of
    an unchanged store still performs ZERO file reads — the (mtime, size) fingerprint in
    _CONVO_CACHE serves it. A grown store is re-read exactly once."""
    appmod = importlib.import_module("app")
    p = _pane("G3", "grok", "grok")
    _mk_chat(p, [("user", "q one"), ("assistant", "a one")])
    _drive(appmod, monkeypatch, addr="G3", kind="grok", pane=p, screen="❯ q one\n\n● a one\n")
    pane_live_mod._CONVO_CACHE.clear()   # the setup drive primed it; the reads below must count
    reads = {"n": 0}
    real = store._turn_windows
    monkeypatch.setattr(store, "_turn_windows",
                        lambda path, ml: (reads.__setitem__("n", reads["n"] + 1), real(path, ml))[1])
    r1 = _get(appmod, "/api/session_log/G3?tail=4000&tools=0").json()
    assert reads["n"] == 1 and r1["lines"]
    r2 = _get(appmod, "/api/session_log/G3?tail=4000&tools=0").json()
    assert reads["n"] == 1                                     # unchanged -> NO re-read
    assert r2["lines"] == r1["lines"]
    store.append_assistant_message(p, "a one extended", now=_t(200))
    r3 = _get(appmod, "/api/session_log/G3?tail=4000&tools=0").json()
    assert reads["n"] == 2                                     # changed -> exactly one re-read
    assert "a one extended" in r3["lines"]


def _write_big_chat(chat_id, n_turns=400, body_lines=40):
    """Overwrite a minted chat's .md with a synthetic BIG store (valid frontmatter + headings)."""
    path = store._find_chat_file(chat_id)
    parts = [path.read_text(encoding="utf-8")]                 # keep the real frontmatter + header
    for i in range(n_turns):
        when = _t(i).strftime("%Y-%m-%d %H:%M:%S Europe/Athens")
        role = "user" if i % 2 == 0 else "assistant"
        body = "\n".join(f"turn {i} body line {j} — some prose content here" for j in range(body_lines))
        parts.append(f"\n## {when} - {role}\n\n{body}\n")
    path.write_text("".join(parts), encoding="utf-8")
    return path


def test_tail_read_is_bounded_for_a_big_store(chatdir, monkeypatch):
    """A ~700 KB store asked for its last 50 lines must NOT be read whole: the window the parser
    saw stays a small fraction of the file, and the served stream is exactly the full read's
    tail — bounded by what is SERVED, not by the file's size."""
    p = _pane("B1", "kimi", "kimi")
    cid = _mk_chat(p, [("user", "seed"), ("assistant", "seed reply")])
    path = _write_big_chat(cid)
    size = path.stat().st_size
    assert size > 400_000                                      # the premise: genuinely big
    full_lines, full_turns = store.conversation_markers_with_turns(cid, max_lines=0)
    seen = {"bytes": 0}
    real_split = store._split_turns
    monkeypatch.setattr(store, "_split_turns",
                        lambda text: (seen.__setitem__("bytes", max(seen["bytes"], len(text))),
                                      real_split(text))[1])
    lines, turns = store.conversation_markers_with_turns(cid, max_lines=50)
    assert lines == full_lines[-50:]                           # same content as the full read's tail
    cut = len(full_lines) - 50
    assert [t["i"] for t in turns] == [t["i"] - cut for t in full_turns if t["i"] >= cut]
    assert seen["bytes"] < size // 2                           # bounded: a tail window, not the file


def test_tail_read_falls_back_to_full_file_when_uncapped(chatdir):
    """max_lines=0 (uncapped callers — the leak auditor, plain transcript tooling) keeps the old
    full-read semantics, byte-for-byte."""
    p = _pane("B2", "kimi", "kimi")
    cid = _mk_chat(p, [("user", "u one"), ("assistant", "a one"), ("user", "u two")])
    lines, turns = store.conversation_markers_with_turns(cid, max_lines=0)
    assert _turn_texts(lines, "user") == ["u one", "u two"]
    assert len(turns) == 3
