"""SINGLE-SOURCE user turns — the VIEW lanes (2026-07-24).

The durable write path shipped the single-source rule in ddb5749 (the send box is the ONLY
user-turn writer; every pane is parsed assistant-only by the sweep). This file pins the VIEW-side
follow-up: ONE RULE across the two remaining view lanes —

  * wherever a SEND-BOX-DRIVEN chat maps, the clean durable .md IS the view
    (``conversation_markers`` — already the finished strip+overlay);
  * wherever none maps (a pane-driven pane/recording), the faithful PTY parse is the view,
    user rows and all — marked, never stripped (those rows are the ONLY user context there).

Pinned contracts:

  * /api/session_log serves the .md for ANY send-box-driven pane — including a NON-history kind
    (hermes) and a send-box-driven KIMI pane (whose stored convo is otherwise only deferred and
    loses to the PTY live-parse) — with ZERO PTY-echo user rows;
  * /api/session_log for a pane-driven pane is UNCHANGED (PTY parse, user rows shown — the
    documented intentional divergence);
  * /recordings/{sid} renders ``conversation_markers`` as its body, marked "conversation view
    (whole chat)", resolving the chat even for a CLOSED pane via the recorder meta's pid+start
    identity link; a no-chat / not-send-box / link-less recording keeps today's faithful parse,
    marked "raw replay (pane-driven)"; ``?view=raw`` forces the replay;
  * the recorder meta carries the pid identity link for NEW recordings and HEALS it onto
    pre-existing open ones;
  * the three surfaces (session_log, durable .md, recording page) agree on user turns.
"""
from __future__ import annotations

import asyncio
import html
import importlib
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from observatory import config

store = importlib.import_module("chat_history.store")
recordings_mod = importlib.import_module("api.recordings")
from recorder import store as recorder_store

_T0 = datetime(2026, 7, 24, 12, 0, 0, tzinfo=timezone.utc)


def _t(secs):
    return _T0 + timedelta(seconds=secs)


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


def _pane(pane_id="P1", runtime="kimi", command="kimi", pid=4242, start=1.0):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid, "process_start_time": start,
            "runtime": runtime, "command": command, "cwd": "/tmp/ws"}


def _mk_sendbox_chat(pane, turns, *, from_sendbox=True):
    """turns: [(role, text), ...] appended in order; user turns via the send route by default."""
    for i, (role, text) in enumerate(turns):
        if role == "user":
            store.append_user_message(pane, text, now=_t(i * 5), from_sendbox=from_sendbox)
        else:
            store.append_assistant_message(pane, text, now=_t(i * 5 + 1))
    return store.lookup_chat_id(pane)


def _md_user_turns(chat_id):
    rec = store.read_chat(chat_id)
    return [t["text"] for t in (rec or {}).get("turns_detail", []) if t["role"] == "user"]


def _marker_user_turns(lines):
    """User-turn texts out of a ``❯ user`` / ``● assistant`` marker stream."""
    out, cur, buf = [], None, []
    for ln in list(lines) + ["❯ user"]:
        if ln in ("❯ user", "● assistant"):
            if cur == "user":
                text = "\n".join(buf).strip()
                if text:
                    out.append(text)
            cur = "user" if ln == "❯ user" else "assistant"
            buf = []
        elif cur == "user":
            buf.append(ln)
    return out


def _seed_recording(sid, text_lines, kind="antigravity", pid=999, created_at=1.0):
    """Write a real open recording for `sid` via the recorder store (pane dict shaped like
    list_panes_rich output — pid included, as the identity link now requires)."""
    pane = {"pane_id": sid, "agent_kind": kind, "command": kind, "session": f"{kind}-pane",
            "cwd": "", "created_at": created_at}
    if pid is not None:
        pane["pid"] = pid
    recorder_store.sync([pane], {sid: "\n".join(text_lines)}, now=1.0)


def _rec_body(html_text):
    # The 2026-07-24 "when said" card renders an additive time-chip <span> on each turn's marker
    # line in the conversation view — strip it here so these pins assert the (byte-identical)
    # marker-line TEXT stream, exactly as before.
    m = re.search(r'<pre class="rec-body">(.*?)</pre>', html_text, re.S)
    if not m:
        return ""
    body = re.sub(r' ?<span class="rec-chip"[^>]*>[^<]*</span>', "", m.group(1))
    return html.unescape(body)


def _patch_live_pane(appmod, monkeypatch, *, addr, kind, screen):
    """Fake a LIVE pane of `kind` for the /api/session_log lane (test_recorder_api's pattern)."""
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda t: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes",
                        lambda: [{"addr": addr, "pane_id": addr, "command": kind}])
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (4242, kind))
    monkeypatch.setattr(appmod.transcript_mod, "is_startup_screen", lambda cap: False)


# --- session_log: the send-box widening --------------------------------------

_KIMI_SCREEN = "✦ hi\n\n● reply one\n\n✦ echo only turn\n\n● reply two\n"


def test_session_log_sendbox_hermes_serves_md_not_pty(chatdir, monkeypatch):
    """THE widening: hermes is NOT a durable-history kind, so a send-box-driven hermes pane used
    to keep the PTY lane. Now the clean .md is served — user turns match the durable .md exactly
    (count/text/order) and the PTY-only echo row never appears."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="H1", runtime="hermes", command="hermes")
    cid = _mk_sendbox_chat(p, [("user", "hi"), ("assistant", "hello there"),
                               ("user", "tell a story"), ("assistant", "once upon a time")])
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    # The live screen carries a user row the send box NEVER saw (typed directly): the PTY lane
    # would show it; the single-source .md must not.
    _patch_live_pane(appmod, monkeypatch, addr="H1", kind="hermes",
                     screen="❯ typed directly into the pane\nsome reply text\n")

    d = _get(appmod, "/api/session_log/H1?tail=4000&tools=0").json()
    assert d["source"] == "hermes"
    assert _marker_user_turns(d["lines"]) == _md_user_turns(cid) == ["hi", "tell a story"]
    assert "typed directly into the pane" not in "\n".join(d["lines"])
    assert "once upon a time" in d["lines"]


def test_session_log_sendbox_kimi_serves_md_outright_not_deferred(chatdir, monkeypatch):
    """Kimi's stored convo is otherwise only DEFERRED (the PTY live-parse wins when non-empty).
    A send-box-driven kimi pane must serve the .md outright: the live parse still carries PTY
    user rows ('echo only turn' below), exactly what the rule removes."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="K9", runtime="kimi", command="kimi")
    cid = _mk_sendbox_chat(p, [("user", "hi"), ("assistant", "reply one"),
                               ("user", "tell a story"), ("assistant", "reply two")])
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="K9", kind="kimi", screen=_KIMI_SCREEN)

    d = _get(appmod, "/api/session_log/K9?tail=4000&tools=0").json()
    assert d["source"] == "kimi"
    assert _marker_user_turns(d["lines"]) == _md_user_turns(cid) == ["hi", "tell a story"]
    assert "echo only turn" not in "\n".join(d["lines"])     # the PTY-only row is GONE


def test_session_log_pane_driven_kimi_keeps_pty_user_rows(chatdir, monkeypatch):
    """The intentional divergence, pinned: a pane-driven pane (no send-box turn ever) keeps the
    faithful PTY parse — its user rows are the ONLY user context that exists (the single-source
    .md deliberately has none)."""
    appmod = importlib.import_module("app")
    monkeypatch.setattr(store, "resolve_pane",
                        lambda sid: _pane(pane_id=sid, runtime="kimi", command="kimi"))
    _patch_live_pane(appmod, monkeypatch, addr="K0", kind="kimi", screen=_KIMI_SCREEN)

    d = _get(appmod, "/api/session_log/K0?tail=4000&tools=0").json()
    assert d["source"] == "kimi"
    assert _marker_user_turns(d["lines"]) == ["hi", "echo only turn"]   # PTY rows SHOWN


def test_session_log_sendbox_hermes_all_tab_unchanged(chatdir, monkeypatch):
    """The widening is the CONVERSATION (prose) tab only: the All tab (tools=1) keeps the live
    screen parse, which carries the tool blocks the prose history omits — for every kind."""
    appmod = importlib.import_module("app")
    appmod._HERMES_TRANSCRIPT_CACHE.clear()
    p = _pane(pane_id="H2", runtime="hermes", command="hermes")
    _mk_sendbox_chat(p, [("user", "hi"), ("assistant", "hello there")])
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="H2", kind="hermes",
                     screen="❯ typed directly into the pane\nworking…\n")

    d = _get(appmod, "/api/session_log/H2?tail=4000&tools=1").json()
    assert "typed directly into the pane" in "\n".join(d["lines"])   # live parse kept


def test_session_log_claude_regression_still_serves_md(chatdir, monkeypatch):
    """Regression: the durable-history kinds already served the .md on the prose tab — unchanged."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="C1", runtime="claude", command="claude")
    cid = _mk_sendbox_chat(p, [("user", "hi"), ("assistant", "hello from claude")])
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="C1", kind="claude", screen="⏺ Welcome\n")

    d = _get(appmod, "/api/session_log/C1?tail=4000&tools=0").json()
    assert d["source"] == "claude"
    assert _marker_user_turns(d["lines"]) == _md_user_turns(cid) == ["hi"]


def test_session_log_sendbox_SHELL_pane_keeps_capture_lane(chatdir, monkeypatch):
    """The widening is scoped to AGENT panes: a shell pane can carry a send-box chat too (the
    send box works for any pane) but is never swept — its .md holds bare user turns with no
    replies, which is NOT a conversation. The shell keeps its live-screen 'capture' lane."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="S1", runtime="bash", command="bash")
    _mk_sendbox_chat(p, [("user", "ls -la")])            # a command sent via the box — no replies
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="S1", kind="bash", screen="$ ls -la\nfile_a  file_b\n")

    d = _get(appmod, "/api/session_log/S1?tail=4000&tools=0").json()
    assert d["source"] == "capture"                        # NOT the user-turns-only .md
    assert "file_a  file_b" in d["lines"]


# --- recording page: same rule, no overlay -------------------------------------

_AGY_RAW = ["> RAW ONLY ECHO ZZ", "", "  a raw reply", "", ">", "? for shortcuts"]


def test_recording_page_live_pane_serves_conversation_view(chatdir, recdir, monkeypatch):
    """Chat maps (live resolve) AND send-box-driven → the body IS conversation_markers(chat_id),
    marked 'conversation view (whole chat)'; the raw recording's PTY echo never appears."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="R1", runtime="antigravity", command="agy", pid=999, start=1.0)
    cid = _mk_sendbox_chat(p, [("user", "hello from send box"), ("assistant", "a clean reply")])
    _seed_recording("R1", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)          # live pane

    r = _get(appmod, "/recordings/R1")
    assert r.status_code == 200
    assert "Conversation view (whole chat)" in r.text
    body = _rec_body(r.text)
    assert "hello from send box" in body and "a clean reply" in body
    assert "RAW ONLY ECHO ZZ" not in body
    assert _marker_user_turns(body.splitlines()) == _md_user_turns(cid)


def test_recording_page_closed_pane_resolves_via_meta_identity(chatdir, recdir, monkeypatch):
    """The MUST-VERIFY link: the pane is DEAD (ptyd no longer knows it → resolve_pane degrades to
    a bare pane_id, whose registry lookup misses). The recorder meta's pid+started_at rebuilds
    the exact strong identity the send route used, so the closed recording still maps."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="R2", runtime="antigravity", command="agy", pid=999, start=1.0)
    cid = _mk_sendbox_chat(p, [("user", "hello from send box"), ("assistant", "a clean reply")])
    _seed_recording("R2", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    # dead pane: ptyd gives nothing — the degraded bare identity misses the registry.
    monkeypatch.setattr(store, "resolve_pane", lambda sid: {"pane_id": sid, "addr": sid})

    r = _get(appmod, "/recordings/R2")
    assert r.status_code == 200
    assert "Conversation view (whole chat)" in r.text
    body = _rec_body(r.text)
    assert "hello from send box" in body
    assert "RAW ONLY ECHO ZZ" not in body
    assert _marker_user_turns(body.splitlines()) == _md_user_turns(cid)


def test_recording_page_no_chat_raw_replay_byte_identical(chatdir, recdir, monkeypatch):
    """No resolvable chat → today's behavior byte-for-byte (_parse_recorded → parsed or raw),
    marked 'raw replay (pane-driven)'."""
    appmod = importlib.import_module("app")
    _seed_recording("R3", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: {"pane_id": sid, "addr": sid})

    r = _get(appmod, "/recordings/R3")
    assert r.status_code == 200
    assert "Raw replay (pane-driven)" in r.text
    parsed = recordings_mod._parse_recorded(_AGY_RAW, "antigravity", True)
    expected = "\n".join(parsed) if parsed else "\n".join(_AGY_RAW)
    assert _rec_body(r.text) == expected          # byte-identical to today
    assert "RAW ONLY ECHO ZZ" in r.text


def test_recording_page_chat_without_sendbox_keeps_raw_replay(chatdir, recdir, monkeypatch):
    """A chat exists but was never send-box-driven (crew/engine-typed, or plain-appended): its
    .md deliberately has no send-box user turns, so the faithful PTY replay stays."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="R4", runtime="antigravity", command="agy", pid=999, start=1.0)
    _mk_sendbox_chat(p, [("user", "typed by the engine"), ("assistant", "a reply")],
                     from_sendbox=False)
    _seed_recording("R4", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)

    r = _get(appmod, "/recordings/R4")
    assert "Raw replay (pane-driven)" in r.text
    assert "RAW ONLY ECHO ZZ" in r.text
    assert "typed by the engine" not in _rec_body(r.text)


def test_recording_page_old_recording_without_link_degrades(chatdir, recdir, monkeypatch):
    """An OLD recording (meta predates the pid link) with a mappable chat: the bare identity
    misses and there is no pid to rebuild with → graceful raw replay, never an error."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="R5", runtime="antigravity", command="agy", pid=999, start=1.0)
    _mk_sendbox_chat(p, [("user", "hello from send box"), ("assistant", "a clean reply")])
    _seed_recording("R5", _AGY_RAW, kind="antigravity", pid=None, created_at=1.0)   # no pid
    monkeypatch.setattr(store, "resolve_pane", lambda sid: {"pane_id": sid, "addr": sid})

    r = _get(appmod, "/recordings/R5")
    assert r.status_code == 200
    assert "Raw replay (pane-driven)" in r.text
    assert "RAW ONLY ECHO ZZ" in r.text


def test_recording_page_view_raw_forces_replay(chatdir, recdir, monkeypatch):
    """The raw transcript stays reachable: ?view=raw bypasses the conversation view even when a
    send-box-driven chat maps."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="R6", runtime="antigravity", command="agy", pid=999, start=1.0)
    _mk_sendbox_chat(p, [("user", "hello from send box"), ("assistant", "a clean reply")])
    _seed_recording("R6", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)

    r = _get(appmod, "/recordings/R6?view=raw")
    assert r.status_code == 200
    assert "Raw replay (pane-driven)" in r.text
    assert "RAW ONLY ECHO ZZ" in r.text
    assert "hello from send box" not in _rec_body(r.text)


# --- the recorder meta identity link -----------------------------------------

def test_recorder_meta_records_pid_for_new_recordings(recdir):
    _seed_recording("M1", ["one line"], kind="codex", pid=4711, created_at=7.5)
    meta = json.loads((recdir / "open" / "M1.meta.json").read_text(encoding="utf-8"))
    assert meta["pid"] == 4711
    assert meta["started_at"] == 7.5


def test_recorder_meta_heals_pid_onto_preexisting_recordings(recdir):
    """A recording registered before the link shipped (no pid in its meta) gets it stamped ONCE
    on the next sync that sees the live pane's pid — its future closed page can then map."""
    _seed_recording("M2", ["first frame"], kind="codex", pid=None, created_at=7.5)
    meta = json.loads((recdir / "open" / "M2.meta.json").read_text(encoding="utf-8"))
    assert meta.get("pid") is None
    pane = {"pane_id": "M2", "agent_kind": "codex", "command": "codex", "session": "p",
            "cwd": "", "created_at": 7.5, "pid": 4711}
    recorder_store.sync([pane], {"M2": "first frame\nsecond line"}, now=2.0)
    meta = json.loads((recdir / "open" / "M2.meta.json").read_text(encoding="utf-8"))
    assert meta["pid"] == 4711


# --- the three-surface consistency pin -----------------------------------------

def test_three_surfaces_agree_on_user_turns(chatdir, recdir, monkeypatch):
    """THE point of the card: for one send-box-driven pane, /api/session_log, the durable .md
    and /recordings/{sid} show the SAME user turns (content + order)."""
    appmod = importlib.import_module("app")
    p = _pane(pane_id="P9", runtime="antigravity", command="agy", pid=999, start=1.0)
    cid = _mk_sendbox_chat(p, [("user", "hi"), ("assistant", "reply one"),
                               ("user", "tell a story"), ("assistant", "reply two")])
    _seed_recording("P9", _AGY_RAW, kind="antigravity", pid=999, created_at=1.0)
    monkeypatch.setattr(store, "resolve_pane", lambda sid: p)
    _patch_live_pane(appmod, monkeypatch, addr="P9", kind="antigravity", screen="> hi\n\n  …\n")

    sl = _get(appmod, "/api/session_log/P9?tail=4000&tools=0").json()
    rec_page = _get(appmod, "/recordings/P9")
    md_users = _md_user_turns(cid)
    assert _marker_user_turns(sl["lines"]) == md_users == ["hi", "tell a story"]
    assert _marker_user_turns(_rec_body(rec_page.text).splitlines()) == md_users
