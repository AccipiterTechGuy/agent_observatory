"""test_chat_history.py — chat_history/ unit + scenario tests (chat_history_build_handoff.md).

Every filesystem artifact lives under pytest's tmp_path via a monkeypatched
config.CHAT_HISTORY_DIR — never the real pane_logs/ dir. No module-level RAM state to reset:
the package reads identity/registry from disk each call.

Covers the handoff "Tests Required" list: id never reused / atomic+persistent registry;
same pane session -> same chat id; new identity -> new id; user-message Markdown frontmatter +
timestamped section; multiline preserved; key-only sends don't append; restart simulation
(clear in-memory state -> same pane metadata maps back to the same file).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import pytest

from observatory import config
from chat_history import ids, store, timekeeper


@pytest.fixture
def chatdir(tmp_path, monkeypatch):
    d = tmp_path / "pane_logs" / "chat_history"
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", d)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    # ARM the direct-terminal door: it ships disarmed per CLI
    # (chat_history.ingress.direct_armed); these tests exercise the mechanism.
    monkeypatch.setattr(config, "CHAT_HISTORY_DIRECT_TERMINAL_KINDS", ("*",))
    # The store's derived per-chat cache is process-global; without this a test inherits the
    # previous one's dedup/pending state for a reused pane identity.
    store._DEDUP_CACHE.clear()
    yield d
    store._DEDUP_CACHE.clear()


# A fixed local-ish instant so id/timestamp strings are deterministic.
NOW = datetime(2026, 6, 16, 10, 15, 30, tzinfo=timezone(timedelta(hours=3)))


def _pane(pane_id="cc206f1db459", pid=4242, created=1718524530.0,
          runtime="hermes", command="hermes", cwd=str(Path.home() / "agent_observatory_v1" / "sandbox")):
    return {"pane_id": pane_id, "addr": pane_id, "pid": pid,
            "process_start_time": created, "created_at": created,
            "runtime": runtime, "command": command, "cwd": cwd}


def _read(d, chat_id):
    return (d / f"{chat_id}.md").read_text(encoding="utf-8")


# ---- id generator -----------------------------------------------------------

def test_new_id_shape_and_registry_persist(chatdir):
    cid = ids.new_chat_id(NOW)
    assert cid.startswith("chat_20260616_101530_")
    assert ids.is_valid_id(cid)
    reg = json.loads((chatdir / "id_registry.json").read_text(encoding="utf-8"))
    assert cid in reg["ids"]                       # persisted
    assert ids.is_used(cid)


def test_id_never_returns_a_registered_id(chatdir, monkeypatch):
    """Force the entropy source to collide once, then verify the generator RETRIES."""
    first = ids.new_chat_id(NOW)                    # reserve a known id
    collide_token = first.rsplit("_", 1)[1]
    tokens = iter([collide_token, collide_token, "deadbeef"])
    monkeypatch.setattr(ids, "_random_token", lambda: next(tokens))
    second = ids.new_chat_id(NOW)
    assert second != first
    assert second.endswith("_deadbeef")
    assert ids.is_used(first) and ids.is_used(second)


def test_registry_written_atomically_no_tmp_left(chatdir):
    ids.new_chat_id(NOW)
    leftovers = list(chatdir.glob(".*tmp")) + list(chatdir.glob("*.tmp"))
    assert leftovers == []                          # tempfile replaced, nothing dangling


# ---- chat_for_pane identity -------------------------------------------------

def test_same_pane_session_same_chat_id(chatdir):
    p = _pane()
    a = store.chat_for_pane(p, now=NOW)
    b = store.chat_for_pane(p, now=NOW)
    assert a["ok"] and b["ok"]
    assert a["chat_id"] == b["chat_id"]
    assert a["created"] is True and b["created"] is False


def test_new_process_identity_gets_new_chat_id(chatdir):
    a = store.chat_for_pane(_pane(pid=1, created=100.0), now=NOW)
    b = store.chat_for_pane(_pane(pid=2, created=200.0), now=NOW)   # same pane_id, new process
    assert a["chat_id"] != b["chat_id"]


def test_new_pane_id_gets_new_chat_id(chatdir):
    a = store.chat_for_pane(_pane(pane_id="AAA"), now=NOW)
    b = store.chat_for_pane(_pane(pane_id="BBB"), now=NOW)
    assert a["chat_id"] != b["chat_id"]


def test_pane_without_identity_refused(chatdir):
    out = store.chat_for_pane({}, now=NOW)
    assert out["ok"] is False


# ---- append_user_message ----------------------------------------------------

def test_append_user_message_writes_frontmatter_and_section(chatdir):
    out = store.append_user_message(_pane(), "hi", now=NOW)
    assert out["ok"] and out["appended"]
    text = _read(chatdir, out["chat_id"])
    assert text.startswith("---\n")
    assert f"chat_id: {out['chat_id']}" in text
    assert "pane_id: cc206f1db459" in text
    assert "runtime: hermes" in text
    # the cwd as the frontmatter's scalar form: raw on POSIX, JSON-quoted where it carries a
    # character outside the plain set (a Windows `C:\Users\…` backslash) — and either reads back
    cwd = str(Path.home() / "agent_observatory_v1" / "sandbox")
    assert f"cwd: {store._yaml_scalar(cwd)}" in text
    assert store._parse_frontmatter(text)["cwd"] == cwd
    assert f"# Chat {out['chat_id']}" in text
    assert "2026-06-16 10:15:30 " in text           # local date/time
    # timestamped user section + body + its INGRESS PROVENANCE (chat_history/ingress.py):
    # the marker rides in the HEADING, so the visible message text is byte-identical.
    assert "- user [direct_terminal]\n\nhi\n" in text
    assert out["source"] == "direct_terminal"     # no explicit door named -> the terminal


def test_a_windows_cwd_is_json_quoted_in_the_frontmatter_and_reads_back(chatdir):
    """The persisted `cwd:` form for a Windows-shaped cwd, pinned on every OS: a backslash is
    outside the plain-scalar set, so the value is JSON-quoted (a valid YAML flow scalar) and the
    frontmatter reader decodes it back to the exact path."""
    cwd = "C:\\Users\\alice\\agent_observatory_v1\\sandbox"
    out = store.append_user_message(_pane(cwd=cwd), "hi", now=NOW)
    text = _read(chatdir, out["chat_id"])
    assert 'cwd: "C:\\\\Users\\\\alice\\\\agent_observatory_v1\\\\sandbox"\n' in text
    assert store._parse_frontmatter(text)["cwd"] == cwd


def test_multiline_user_text_preserved(chatdir):
    body = "line one\nline two\n  indented three"
    out = store.append_user_message(_pane(), body, now=NOW)
    text = _read(chatdir, out["chat_id"])
    assert body in text


def test_two_messages_append_in_order_one_header(chatdir):
    p = _pane()
    store.append_user_message(p, "first", now=NOW)
    store.append_user_message(p, "second", now=NOW)
    text = _read(chatdir, store.chat_for_pane(p, now=NOW)["chat_id"])
    assert text.count("---\n") == 2                 # exactly one frontmatter block
    assert text.index("first") < text.index("second")
    assert text.count("- user") == 2


def test_empty_and_whitespace_text_not_appended(chatdir):
    for bad in (None, "", "   ", "\n\t "):
        out = store.append_user_message(_pane(), bad, now=NOW)
        assert out["appended"] is False
    assert list(chatdir.glob("chat_*.md")) == []    # nothing created


def test_disabled_is_a_noop(chatdir, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", False)
    out = store.append_user_message(_pane(), "hi", now=NOW)
    assert out["appended"] is False
    assert list(chatdir.glob("chat_*.md")) == []


# ---- restart simulation -----------------------------------------------------

def test_restart_same_metadata_maps_back_to_same_file(chatdir):
    """Clearing in-memory state (there is none; the registry on disk is the truth) and
    re-resolving the SAME pane metadata must return the SAME chat file."""
    p = _pane()
    first = store.append_user_message(p, "before restart", now=NOW)
    # Simulate a fresh process: nothing cached, registry re-read from disk.
    again = store.chat_for_pane(p, now=NOW)
    assert again["chat_id"] == first["chat_id"]
    assert again["created"] is False
    store.append_user_message(p, "after restart", now=NOW)
    text = _read(chatdir, first["chat_id"])
    assert "before restart" in text and "after restart" in text


# ---- assistant capture (Phase 2) --------------------------------------------

def test_assistant_dedupe_by_hash(chatdir):
    p = _pane()
    a = store.append_assistant_message(p, "reply body", now=NOW)
    b = store.append_assistant_message(p, "reply body", now=NOW)   # repaint duplicate
    assert a["appended"] is True and b["appended"] is False
    text = _read(chatdir, a["chat_id"])
    assert text.count("- assistant") == 1


def test_assistant_fragment_suppressed(chatdir):
    p = _pane()
    store.append_assistant_message(p, "the full and complete answer", now=NOW)
    frag = store.append_assistant_message(p, "the full and complete", now=NOW)   # older partial
    assert frag["appended"] is False and frag["skipped"] == "fragment"
    assert _read(chatdir, frag["chat_id"]).count("- assistant") == 1


# A role-marker stream like observatory.transcript / pty_transcript.parse emit.
_MARKER_LINES = [
    "❯ user", "what is 2+2?", "",
    "● assistant", "[tool: calc]", "It is 4.", "Anything else?", "",
    "❯ user", "no thanks", "",
    "● assistant", "Goodbye!", "",
]


def test_extract_assistant_blocks_prose_only():
    blocks = store._extract_assistant_blocks(_MARKER_LINES)
    assert blocks == ["It is 4.\nAnything else?", "Goodbye!"]   # tool line dropped


def test_sync_assistant_messages_appends_each_block(chatdir):
    p = _pane()
    out = store.sync_assistant_messages(p, _MARKER_LINES, source="claude", now=NOW)
    assert out["appended"] == 2
    text = _read(chatdir, out["chat_id"])
    assert text.count("- assistant") == 2
    assert "It is 4." in text and "Goodbye!" in text
    assert "[tool: calc]" not in text                 # tool noise excluded


def test_sync_assistant_idempotent_on_repoll(chatdir):
    p = _pane()
    store.sync_assistant_messages(p, _MARKER_LINES, source="claude", now=NOW)
    again = store.sync_assistant_messages(p, _MARKER_LINES, source="claude", now=NOW)
    assert again["appended"] == 0                     # nothing new on a re-read
    assert _read(chatdir, again["chat_id"]).count("- assistant") == 2


def test_sync_assistant_rejects_untrusted_source(chatdir):
    # The generic raw screen-scrape sources (no completion gate) stay excluded. Per-runtime sources
    # (incl. hermes/grok/wavefront) are trusted now — their dedicated parsers are completion-gated.
    for bad in ("pty", "capture", "recorded-raw", "startup", "pending", "none"):
        out = store.sync_assistant_messages(_pane(), _MARKER_LINES, source=bad, now=NOW)
        assert out["appended"] == 0 and out["ok"] is False
    assert list(chatdir.glob("chat_*.md")) == []      # nothing written


def test_sync_assistant_missing_source_refused(chatdir):
    # The exported helper must enforce the trust gate itself, not rely on the call site:
    # a missing/None source is untrusted and appends nothing (codex hardening note).
    out = store.sync_assistant_messages(_pane(), _MARKER_LINES, source=None, now=NOW)
    assert out["ok"] is False and out["appended"] == 0
    assert list(chatdir.glob("chat_*.md")) == []


def test_is_trusted_source_default(chatdir):
    assert store.is_trusted_source("claude") and store.is_trusted_source("codex")
    # terminal-only runtimes are trusted now (completion-gated parsers + full-history dedup)
    assert store.is_trusted_source("hermes") and store.is_trusted_source("wavefront")
    assert store.is_trusted_source("qwen") and store.is_trusted_source("grok")
    # the generic raw screen-scrape source has no completion gate -> still untrusted
    assert not store.is_trusted_source("pty")
    assert not store.is_trusted_source("")


def test_assistant_disabled_flag(chatdir, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_ASSISTANT_ENABLED", False)
    assert store.is_trusted_source("claude") is False
    out = store.sync_assistant_messages(_pane(), _MARKER_LINES, source="claude", now=NOW)
    assert out["appended"] == 0


# ---- identity fallback when pid/start unavailable ---------------------------

def test_identity_falls_back_to_created_at(chatdir):
    pane_no_pid = {"pane_id": "Z9", "addr": "Z9", "created_at": 555.0,
                   "runtime": "claude", "command": "claude", "cwd": "/tmp"}
    a = store.chat_for_pane(pane_no_pid, now=NOW)
    b = store.chat_for_pane(pane_no_pid, now=NOW)
    assert a["chat_id"] == b["chat_id"]             # stable on created_at alone


def test_weird_command_does_not_break_frontmatter(chatdir):
    pane = _pane(command='claude --flag "x: y" #odd')
    out = store.append_user_message(pane, "hi", now=NOW)
    text = _read(chatdir, out["chat_id"])
    # Frontmatter must still be a clean 2-fence block parseable line-by-line.
    fm = text.split("---\n", 2)[1]
    for line in fm.splitlines():
        assert ": " in line or line == ""          # every field is still key: value


# ---- send-route hook: POST /api/pane/{addr}/send ----------------------------
#
# Driven in-process through httpx ASGITransport (same pattern as test_endpoints). The
# real send is stubbed so the test is deterministic and never touches ptyd; the chat-history
# write is the real code under config.CHAT_HISTORY_DIR -> tmp_path.

def _post_send(addr, body, *, accept=True, monkeypatch, chatdir):
    import asyncio
    import importlib
    httpx = pytest.importorskip("httpx")
    appmod = importlib.import_module("app")
    from observatory import actions, config as appconfig

    monkeypatch.setattr(appconfig, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appconfig, "CHAT_HISTORY_ENABLED", True)
    # Stub the real keystroke send: accept (ok+sent) or refuse (unknown pane). An accepted send
    # of TEXT also carries ptyd's committed input-ledger event — that event, not ok/sent, is what
    # authorises a durable turn now (a send that puts text in the box without submitting commits
    # nothing and must record nothing), so the stub has to model it or it models a pane that
    # submitted nothing at all.
    def _send(*a, **k):
        if not accept:
            return {"ok": False, "sent": False, "error": "pane no longer exists"}
        text = k.get("text")
        out = {"ok": True, "sent": True, "session_started_at": 1718524530.0}
        if isinstance(text, str) and text.strip():
            out["input_seq"] = 1
            out["input_events"] = [{"seq": 1, "source": "observatory_sendbox",
                                    "at": 1718524530.0, "text": text}]
        return out

    monkeypatch.setattr(actions, "send_to_pane_by_id", _send)
    # Pin the resolved pane identity (don't reach for a live ptyd in the test).
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pane_id=pid))

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post(f"/api/pane/{addr}/send", json=body)

    return asyncio.run(_go())


def test_route_logs_user_text_once(chatdir, monkeypatch):
    r = _post_send("cc206f1db459", {"pane_id": "cc206f1db459", "text": "hello world"},
                   accept=True, monkeypatch=monkeypatch, chatdir=chatdir)
    assert r.status_code == 200
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "hello world" in text
    assert text.count("- user") == 1


def test_route_key_only_send_does_not_log(chatdir, monkeypatch):
    # A menu answer (keys=[...]) and a bare key send carry no user text -> no chat file.
    _post_send("p1", {"pane_id": "p1", "keys": ["down", "enter"]},
               accept=True, monkeypatch=monkeypatch, chatdir=chatdir)
    _post_send("p1", {"pane_id": "p1", "key": "enter"},
               accept=True, monkeypatch=monkeypatch, chatdir=chatdir)
    assert list(chatdir.glob("chat_*.md")) == []


def test_route_failed_send_does_not_log(chatdir, monkeypatch):
    r = _post_send("ghost", {"pane_id": "ghost", "text": "into the void"},
                   accept=False, monkeypatch=monkeypatch, chatdir=chatdir)
    assert r.status_code == 409
    assert list(chatdir.glob("chat_*.md")) == []


def test_route_empty_text_does_not_log(chatdir, monkeypatch):
    # text present but whitespace-only -> not a message (an empty Enter would be key-only).
    _post_send("p2", {"pane_id": "p2", "text": "   "},
               accept=True, monkeypatch=monkeypatch, chatdir=chatdir)
    assert list(chatdir.glob("chat_*.md")) == []


def test_route_session_log_captures_assistant_replies(chatdir, monkeypatch):
    """GET /api/session_log/{addr}: a claude pane parsed from its SCREEN (source=claude) appends
    assistant prose. Phase E: screen-driven (no JSONL). Drives the real route via ASGITransport."""
    import asyncio
    import importlib
    httpx = pytest.importorskip("httpx")
    appmod = importlib.import_module("app")

    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)
    # A claude pane recognised via _agent_process (/proc); its rendered screen parses (claude_transcript)
    # into the two assistant prose blocks + a tool block that the chat store drops.
    _SCREEN = ("❯ what is 2+2?\n\n● It is 4.\nAnything else?\n\n"
               "● Bash(calc)\n  ⎿  4\n\n❯ no thanks\n\n● Goodbye!\n")
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (1234, "claude"))
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda a: 1234)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: _SCREEN)
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [])
    # Pin identity (don't reach for a live ptyd from resolve_pane).
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pane_id=pid))

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.get("/api/session_log/cc206f1db459")

    r = asyncio.run(_go())
    assert r.status_code == 200 and r.json()["source"] == "claude"
    # The on-view capture is fire-and-forget on a dedicated single chat-write thread (so it never
    # blocks the response or the shared request pool). Flush it: a sentinel on the single-worker
    # FIFO pool only resolves after the queued sync has finished.
    appmod._CHAT_WRITE_POOL.submit(lambda: None).result(timeout=5)
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert text.count("- assistant") == 2
    assert "It is 4." in text and "Goodbye!" in text
    assert "[tool: calc]" not in text


def test_route_session_log_cold_view_never_writes_back(chatdir, monkeypatch):
    """DEFECT B regression (run 2026-07-24_0003, live-proven 16:21:59): a COLD
    GET /api/session_log on a pane whose Conversation is served FROM the durable .md must
    leave the chat file BYTE-IDENTICAL — serving never writes. The served stream goes through
    conversation_markers' blank-line strip, so served ≠ stored: before the gate, the on-view
    sync hash-missed and re-appended the store's own turns as NEW sections (two appeared on
    one idle-pane fetch). Two cold fetches here, the file byte-identical across both."""
    import asyncio
    import importlib
    httpx = pytest.importorskip("httpx")
    appmod = importlib.import_module("app")

    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_ENABLED", True)
    # A claude pane, idle; the colour lane finds no live ring in tests and falls through to
    # the stored-.md lane — exactly the lane that re-ingested itself in the wild.
    monkeypatch.setattr(appmod.transcript_mod, "_agent_process", lambda pid: (1234, "claude"))
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda a: 1234)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: "")
    monkeypatch.setattr(appmod.holo_terminal, "list_panes", lambda: [])
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pane_id=pid))
    # pane_sig None → every GET is a COLD build (no perf-gate cache hit), the defect's shape.
    from observatory import pane_cache
    monkeypatch.setattr(pane_cache, "pane_sig", lambda a: None)

    # Seed a send-box chat whose assistant turn carries BLANK LINES — the served stream drops
    # them (conversation_markers), so served ≠ stored and the ungated sync would hash-miss.
    pane = _pane(pane_id="cc206f1db459", runtime="claude", command="claude")
    store.append_user_message(pane, "tell a long story", now=NOW, from_sendbox=True)
    store.sync_messages(pane, ["● assistant", "Chapter one begins.\n\n\nChapter one ends, "
                               "after a blank line or two.", ""], source="claude", now=NOW)
    cid = store.lookup_chat_id(pane)
    before = (chatdir / f"{cid}.md").read_bytes()

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            r1 = await c.get("/api/session_log/cc206f1db459?tools=0")
            r2 = await c.get("/api/session_log/cc206f1db459?tools=0")
            return r1, r2

    r1, r2 = asyncio.run(_go())
    # Flush the fire-and-forget chat-write thread (a sentinel resolves after any queued sync).
    appmod._CHAT_WRITE_POOL.submit(lambda: None).result(timeout=5)
    assert r1.status_code == 200 and r1.json()["source"] == "claude"
    assert "Chapter one ends" in "\n".join(r1.json()["lines"])     # the store lane really served
    assert (chatdir / f"{cid}.md").read_bytes() == before          # …and NEVER wrote back
    assert r2.status_code == 200
    appmod._CHAT_WRITE_POOL.submit(lambda: None).result(timeout=5)
    assert (chatdir / f"{cid}.md").read_bytes() == before


# ---- background archiver (bulletproofs the on-view capture) ------------------

def _archiver_env(chatdir, monkeypatch, screen, kind="claude"):
    """Wire app._archive_chat_history_once for one live SCREEN-scraped claude/codex pane.

    Phase C: the sweep no longer reads durable JSONL — it captures the rendered terminal and
    runs the per-kind screen parser (claude_transcript / codex_transcript) into the shared
    marker stream. So we feed a raw screen via holo_terminal.capture, exactly like the
    qwen/terminal-runtime archiver tests. ``screen`` is a raw terminal string, e.g.
    ``"❯ hi\\n\\n● Hello there friend\\n"``."""
    import importlib
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude", "codex"))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("claude", "codex"))
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": "P1", "agent_kind": kind, "command": kind}])
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda a: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pane_id=pid))
    # Fresh change-gate per test: the sweep's module-level _archive_watch is keyed by pane_id +
    # screen hash, so two tests reusing pane "P1" with the same screen would gate the second out.
    # A4: the sweep + its watch dict live in runtime.loops now (app.py re-exports them), so the
    # rebind has to land THERE — patching app's alias would leave the real dict in use.
    from runtime import loops as loopsmod
    monkeypatch.setattr(loopsmod, "_archive_watch", {})
    # Expose the sweep AND its change-gate together, so a test that models the real cadence
    # (the same screen swept more than once — the store holds a terminal-side turn until it
    # survives a re-render) can clear the gate that would otherwise skip the repeat.
    monkeypatch.setattr(appmod, "_archive_watch", loopsmod._archive_watch,
                        raising=False)   # UNDONE per test — a plain assignment here
                                         # leaks a stale dict into the next one
    return appmod


def test_archiver_captures_assistant_without_viewing(chatdir, monkeypatch):
    """The sweep archives a claude pane's assistant turns from its SCREEN even though
    /api/session_log was never fetched (the on-view gap this closes). Phase C: screen, not JSONL."""
    appmod = _archiver_env(chatdir, monkeypatch, "❯ hi\n\n● Hello there friend\n")
    for _ in range(3):
        appmod._archive_watch.clear()
        appmod._archive_chat_history_once()
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "Hello there friend" in text and "- assistant" in text


def test_archiver_is_idempotent_across_sweeps(chatdir, monkeypatch):
    appmod = _archiver_env(chatdir, monkeypatch, "❯ hi\n\n● Hello there friend\n")
    for _ in range(4):        # well past what the store needs — nothing may accumulate
        appmod._archive_watch.clear()
        appmod._archive_chat_history_once()
    text = next(iter(chatdir.glob("chat_*.md"))).read_text(encoding="utf-8")
    assert text.count("- assistant") == 1
    assert text.count("- user [direct_terminal]") == 1


def _archiver_activity_env(chatdir, monkeypatch, screen, activity, width=80, height=24):
    """Like _archiver_env but the fake pane carries ptyd's last_activity clock + size, and
    capture calls are counted — the activity pre-gate's pins."""
    import importlib
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("claude",))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("claude",))
    state = {"activity": activity, "width": width, "height": height, "calls": 0}

    def _panes():
        return [{"pane_id": "A1", "agent_kind": "claude", "command": "claude",
                 "last_activity": state["activity"],
                 "pane_width": state["width"], "pane_height": state["height"]}]

    def _capture(*a, **k):
        state["calls"] += 1
        return screen

    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", _panes)
    monkeypatch.setattr(appmod.holo_terminal, "pane_pid", lambda a: 4242)
    monkeypatch.setattr(appmod.holo_terminal, "capture", _capture)
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(pane_id=pid))
    from runtime import loops as loopsmod
    monkeypatch.setattr(loopsmod, "_archive_watch", {})
    # Expose the sweep AND its change-gate together, so a test that models the real cadence
    # (the same screen swept more than once — the store holds a terminal-side turn until it
    # survives a re-render) can clear the gate that would otherwise skip the repeat.
    monkeypatch.setattr(appmod, "_archive_watch", loopsmod._archive_watch,
                        raising=False)   # UNDONE per test — a plain assignment here
                                         # leaks a stale dict into the next one
    return appmod, state


def test_archiver_idle_pane_skips_the_capture_entirely(chatdir, monkeypatch):
    """The activity pre-gate: ptyd's last_activity clock (plus pane size) proves the pane
    emitted NOTHING since the last processed sweep, so the captures are skipped ENTIRELY —
    before this, antigravity's full-ring strip (the heaviest capture of any CLI) ran every
    ~8s per pane even when idle; the content-hash watcher only ever skipped the reparse.

    The first pass costs TWO captures for claude since 2026-08-11: the chat screen plus the
    scrollback strip the code/tool sync reads now that claude is in SCROLLBACK_EXTRACT_KINDS
    (measured scroll-off under the direct spawn). The gate's promise is untouched: an IDLE
    pane adds ZERO further captures of either kind."""
    appmod, state = _archiver_activity_env(chatdir, monkeypatch,
                                           "❯ hi\n\n● Hello there friend\n", 1000.0)
    appmod._archive_chat_history_once()
    assert state["calls"] == 2                   # chat screen + the sync's scrollback strip
    appmod._archive_chat_history_once()          # same last_activity: idle
    assert state["calls"] == 2                   # no further capture
    appmod._archive_chat_history_once()
    assert state["calls"] == 2


def test_archiver_recaptures_when_activity_advances(chatdir, monkeypatch):
    appmod, state = _archiver_activity_env(chatdir, monkeypatch,
                                           "❯ hi\n\n● Hello there friend\n", 1000.0)
    appmod._archive_chat_history_once()
    state["activity"] = 1001.0                   # a new PTY byte arrived
    appmod._archive_chat_history_once()
    # The second sweep pays the SCREEN (the gate forced it) but NOT the strip: the content-hash
    # watcher sees byte-identical content and skips the reparse, and the code/tool sync's strip
    # read rides with the reparse. 2 + 1.
    assert state["calls"] == 3


def test_archiver_recaptures_on_resize_without_new_bytes(chatdir, monkeypatch):
    """pyte re-wraps on resize with no new PTY bytes — the pane size is part of the gate key,
    so a bare resize still forces a capture (the content-hash layer then dedups the parse)."""
    appmod, state = _archiver_activity_env(chatdir, monkeypatch,
                                           "❯ hi\n\n● Hello there friend\n", 1000.0)
    appmod._archive_chat_history_once()
    state["width"] = 132
    appmod._archive_chat_history_once()
    # Same arithmetic as the activity-advance pin above: the resize forces the screen capture,
    # while this fake's capture returns identical content, so the strip read is skipped with
    # the reparse. 2 + 1.
    assert state["calls"] == 3


def test_a_scrollback_kind_extracts_from_the_strip_AND_the_screen(monkeypatch):
    """2026-08-11, run 2026-08-10_0002 — the frames a scrollback kind's code/tool sync reads.

    Measured on live claude panes, on ONE ring, in both directions: the strip holds what has
    SCROLLED OFF (those rows enter the ring with real newlines — a four-step journey strip had
    618 lines, 10 tool calls, 5 code changes), while the rows still ON SCREEN sit inside a
    newline-free repaint blob in that same strip — a mid-turn strip put a whole session on ONE
    line and the line-based extractors read 0 from it. So a strip-ONLY read loses the present
    (a claude leg finished at code=0 with the file demonstrably written) and a screen-only read
    loses the past. Both frames, screen last; the stores dedup by digest."""
    from runtime import loops as loopsmod
    monkeypatch.setattr(loopsmod.holo_terminal, "capture",
                        lambda target, **kw: "STRIP one\nSTRIP two" if kw.get("scrollback") else "")
    frames = loopsmod._extract_frames("A1", "claude", "SCREEN one\nSCREEN two")
    assert frames == [["STRIP one", "STRIP two"], ["SCREEN one", "SCREEN two"]]
    # qwen is the other scrollback kind and reads the same two frames.
    assert len(loopsmod._extract_frames("A1", "qwen", "SCREEN")) == 2
    # Every other kind reads the live screen ALONE — no extra ptyd read per sweep.
    calls = []
    monkeypatch.setattr(loopsmod.holo_terminal, "capture",
                        lambda target, **kw: calls.append(kw) or "")
    assert loopsmod._extract_frames("A1", "codex", "SCREEN") == [["SCREEN"]]
    assert calls == [], "a non-scrollback kind paid for a strip read"


def test_a_strip_only_frame_would_lose_the_on_screen_block(monkeypatch):
    """The defect the second frame exists for, executed on the measured shapes: the strip's
    live tail is one glued line (no ● … ( … ) row to match), the screen has the same block
    properly spaced. The union sees it; the strip alone does not."""
    from runtime import loops as loopsmod
    from observatory import claude_code_history as CCH
    glued = ("❯ create a file\u2026●Write(snake_zq.py)ng\u2026(2s)●  \u23bf  Wrote2linestosnake_zq.py "
             "1 def tick(): 2     return \"ZQ\"")
    screen = "\u25cf Write(snake_zq.py)\n  \u23bf  Wrote 2 lines to snake_zq.py\n      1 def tick():"
    assert CCH.extract_code_changes(glued.splitlines()) == []
    monkeypatch.setattr(loopsmod.holo_terminal, "capture",
                        lambda target, **kw: glued if kw.get("scrollback") else "")
    frames = loopsmod._extract_frames("A1", "claude", screen)
    found = [c for lines in frames for c in CCH.extract_code_changes(lines)]
    assert [c["file_path"] for c in found] == ["snake_zq.py"]


def _qwen_archiver_env(chatdir, monkeypatch, screen):
    import importlib
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("qwen",))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("qwen",))
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "Q1", "agent_kind": "qwen", "command": "qwen"}
    ])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(store, "resolve_pane",
                        lambda pid: _pane(pane_id=pid, runtime="qwen", command="qwen"))
    return appmod


def test_archiver_captures_completed_qwen_terminal_reply(chatdir, monkeypatch):
    """Qwen is swept from its visible terminal, never from a native agent log."""
    screen = "\n".join([
        "> hi", "Thought for 0s", "✦ Hello from Qwen.",
        "> Type your message or @path/to/file",
        "YOLO mode (shift + tab to cycle)",
    ])
    appmod = _qwen_archiver_env(chatdir, monkeypatch, screen)
    for _ in range(3):        # a live pane is swept repeatedly over one screen; the store
        appmod._archive_watch.clear()   # holds a terminal-side turn until it survives a render
        appmod._archive_chat_history_once()
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "runtime: qwen" in text
    assert "Hello from Qwen." in text
    assert text.count("- assistant") == 1
    # The sweep is the direct_terminal ingress door: the prompt typed into the pane is
    # archived too, exactly once, with its provenance in the heading.
    assert text.count("- user [direct_terminal]") == 1
    assert "\nhi\n" in text


def test_archiver_stores_the_streaming_qwen_partial_and_grows_it(chatdir, monkeypatch):
    """REVERSED by validation nro 5 / AU rework #3 (was: the half-streamed reply is refused).

    Refusing it meant a long qwen reply was only ever offered at the END of the turn — and by
    then its own `◆` marker had been pushed out of ptyd's 2 MB ring by the streamed repaints, so
    the turn was never stored at all (three live panes, ~20 k-char stories). The sweep now
    archives the turn WHILE IT GROWS and qwen's store (replace-on-grow + overlap-merge) keeps it
    to ONE section — the completion is simply the last growth. SINGLE-SOURCE is unchanged: the
    sweep still archives no user turn.
    """
    appmod = _qwen_archiver_env(
        chatdir, monkeypatch, "> hi\n✦ incomplete reply")
    for _ in range(3):
        appmod._archive_watch.clear()
        appmod._archive_chat_history_once()
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "incomplete reply" in text
    assert text.count("- assistant") == 1
    assert text.count("- user [direct_terminal]") == 1      # the typed prompt, once


@pytest.mark.parametrize("kind, uses_scrollback", [
    ("qwen", True),
    ("hermes", True),
    ("grok", False),
])
def test_archiver_capture_source_matches_runtime_mode(chatdir, monkeypatch, kind, uses_scrollback):
    import importlib
    from runtime import loops as loopsmod

    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS", (kind,))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES", (kind,))
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "R1", "agent_kind": kind, "command": kind},
    ])
    calls = []
    monkeypatch.setattr(
        appmod.holo_terminal, "capture",
        lambda *args, **kwargs: calls.append(kwargs) or "",
    )
    monkeypatch.setattr(loopsmod, "_archive_watch", {})
    monkeypatch.setattr(appmod, "_archive_watch", loopsmod._archive_watch,
                        raising=False)   # UNDONE per test — a plain assignment here
                                         # leaks a stale dict into the next one

    appmod._archive_chat_history_once()

    assert calls
    assert (calls[0].get("scrollback") is not None) is uses_scrollback


def _antigravity_archiver_env(chatdir, monkeypatch, screen):
    import importlib
    appmod = importlib.import_module("app")
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_DIR", chatdir)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_ENABLED", True)
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_KINDS", ("antigravity",))
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ASSISTANT_SOURCES", ("antigravity",))
    monkeypatch.setattr(appmod.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "A1", "agent_kind": "antigravity", "command": "agy"},
    ])
    monkeypatch.setattr(appmod.holo_terminal, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(store, "resolve_pane", lambda pid: _pane(
        pane_id=pid, runtime="antigravity", command="agy",
    ))
    return appmod


def test_archiver_captures_completed_antigravity_terminal_reply(chatdir, monkeypatch):
    """Antigravity receives its own Observatory-owned Markdown history file."""
    screen = "\n".join([
        "> hi", "", "  Hello from Antigravity.", "", ">", "? for shortcuts",
    ])
    appmod = _antigravity_archiver_env(chatdir, monkeypatch, screen)
    appmod._archive_chat_history_once()
    for _ in range(3):
        appmod._archive_watch.clear()
        appmod._archive_chat_history_once()
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "runtime: antigravity" in text
    assert "Hello from Antigravity." in text
    assert text.count("- assistant") == 1
    # The sweep is the direct_terminal ingress door: the prompt typed into the pane is
    # archived too, exactly once, with its provenance in the heading.
    assert text.count("- user [direct_terminal]") == 1
    assert "\nhi\n" in text


def test_archiver_rejects_streaming_antigravity_partial(chatdir, monkeypatch):
    """The in-flight REPLY is still refused — antigravity's parser emits no settled assistant
    block mid-generation, so nothing of the model's is stored early.

    What changed with the second ingress door: the PROMPT beside it is real, submitted input, so
    the sweep records it (once, as direct_terminal). Withholding the whole file until the reply
    settled was only ever a side effect of dropping user turns entirely — and it is the reason a
    turn whose reply never arrives left no trace at all."""
    appmod = _antigravity_archiver_env(
        chatdir, monkeypatch,
        "> hi\nGenerating...\npartial reply\nesc to cancel",
    )
    for _ in range(3):
        appmod._archive_watch.clear()
        appmod._archive_chat_history_once()
    files = list(chatdir.glob("chat_*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert text.count("- user [direct_terminal]") == 1 and "\nhi\n" in text
    assert text.count("- assistant") == 0          # the in-flight reply is NOT stored
    assert "partial reply" not in text


def test_archiver_skips_kinds_outside_archive_set(chatdir, monkeypatch):
    # A pane whose kind is not in CHAT_HISTORY_ARCHIVE_KINDS (here ("claude","codex")) is skipped
    # by the sweep. (Post-Phase-C every kind is screen-scraped; membership is the only gate.)
    appmod = _archiver_env(chatdir, monkeypatch, "❯ hi\n\n● should not be archived\n", kind="hermes")
    appmod._archive_chat_history_once()
    assert list(chatdir.glob("chat_*.md")) == []


def test_archiver_disabled_is_noop(chatdir, monkeypatch):
    appmod = _archiver_env(chatdir, monkeypatch, "❯ hi\n\n● x\n")
    monkeypatch.setattr(appmod.config, "CHAT_HISTORY_ARCHIVE_ENABLED", False)
    appmod._archive_chat_history_once()
    assert list(chatdir.glob("chat_*.md")) == []


# ---- live Conversation view source (lookup_chat_id + conversation_markers) ----

def test_lookup_chat_id_readonly_and_correct(chatdir):
    # chat_for_pane MINTS; lookup_chat_id is its read-only twin — resolves the SAME id, never creates
    # a second chat, and maps each pane identity to its OWN chat (the "correct panel" guarantee).
    pane = _pane(pane_id="P1", runtime="claude", command="claude")
    assert store.lookup_chat_id(pane) is None                       # nothing mapped yet (no mint)
    cid = store.chat_for_pane(pane, now=NOW)["chat_id"]
    assert store.lookup_chat_id(pane) == cid                        # now resolves, read-only
    assert list(chatdir.glob("chat_*.md")) == [chatdir / f"{cid}.md"]  # lookup minted nothing extra
    other = _pane(pane_id="P2", pid=999, created=999.0, runtime="claude", command="claude")
    assert store.lookup_chat_id(other) is None                      # a different pane → no cross-talk


def test_conversation_markers_full_clean_and_dedup(chatdir):
    pane = _pane(pane_id="P1", runtime="claude", command="claude")
    store.append_user_message(pane, "make snake", now=NOW)
    # a streaming partial (+ a status spinner line), then the fuller turn
    store.sync_assistant_messages(
        pane, ["● assistant", "I'll create snake.", "✽ Actualizing… (5s)", ""], source="claude", now=NOW)
    store.sync_assistant_messages(
        pane, ["● assistant", "I'll create snake. Done — it compiles.", ""], source="claude", now=NOW)
    cid = store.lookup_chat_id(pane)

    lines = store.conversation_markers(cid, max_lines=5000)
    assert "❯ user" in lines and "make snake" in lines              # the user turn shows (the bug fix)
    assert "● assistant" in lines and "I'll create snake. Done — it compiles." in lines
    assert not any("Actualizing" in l for l in lines)               # status spinner dropped
    assert "I'll create snake." not in lines                        # streaming partial collapsed
    # change-gate key reflects the file; tail-cap keeps the most recent N lines
    assert store.chat_stat(cid) is not None
    assert store.conversation_markers(cid, max_lines=2) == lines[-2:]


def test_chat_reused_when_id_registry_lost_the_id(chatdir):
    # Regression (the 00:52 wipe): a STABLE pane must keep its chat across a reboot even if the
    # id_registry was truncated/raced/wiped. The durable .md file + the identity entry are the truth —
    # gating reuse on ids.is_used alone re-minted a fresh chat for an unchanged pane, silently
    # splitting its history. A genuinely new identity still starts clean (no inheritance).
    p = _pane()
    first = store.chat_for_pane(p, now=NOW)["chat_id"]
    store.append_user_message(p, "hello", now=NOW)
    # simulate the id_registry losing this id while the .md remains on disk
    reg = ids._load_registry()
    reg["ids"].pop(first, None)
    ids._atomic_write_json(ids.registry_path(), reg)
    assert ids.is_used(first) is False
    # the SAME pane must REUSE its chat (never re-mint) + self-heal the id_registry
    again = store.chat_for_pane(p, now=NOW)
    assert again["chat_id"] == first and again["created"] is False
    assert ids.is_used(first) is True                          # self-healed
    assert len(list(chatdir.glob("chat_*.md"))) == 1          # one chat, no split
    # a genuinely NEW pane (different identity) still starts fresh — no inheritance
    other = store.chat_for_pane(_pane(pid=999, created=999.0), now=NOW)
    assert other["chat_id"] != first and other["created"] is True


def test_chat_reused_when_pane_registry_lost_the_entry(chatdir):
    # Regression (the rapid-restart split): a STABLE pane must keep its chat even if
    # pane_registry.json lost its identity→chat ENTRY (a concurrent-write race during an observatory
    # restart wiped it). The id_registry independently records the identity each chat was minted
    # under, so chat_for_pane RECOVERS the existing chat from there instead of MINTING a fresh one —
    # which silently split the pane's history across two files (one with the user turns, one without).
    p = _pane()
    first = store.chat_for_pane(p, now=NOW)["chat_id"]
    store.append_user_message(p, "hello", now=NOW)
    store.append_assistant_message(p, "hi there", now=NOW)
    # simulate pane_registry losing this identity's entry while the .md + id_registry survive
    reg = store._load_pane_registry()
    reg.get("panes", {}).clear()
    store._save_pane_registry(reg)
    # the SAME pane must REUSE its chat (recovered via the id_registry identity index), never re-mint
    again = store.chat_for_pane(p, now=NOW)
    assert again["chat_id"] == first, "pane must recover its original chat, not split"
    assert len(list(chatdir.glob("chat_*.md"))) == 1, "exactly one chat file — no split"
    # the recovered chat still carries the earlier turns
    body = (chatdir / f"{first}.md").read_text(encoding="utf-8")
    assert "hello" in body and "hi there" in body
    # a genuinely NEW identity still starts fresh — the no-inheritance guarantee holds
    other = store.chat_for_pane(_pane(pid=999, created=999.0), now=NOW)
    assert other["chat_id"] != first and other["created"] is True


def test_find_by_identity_earliest_first(chatdir):
    """ids.find_by_identity returns chats for an identity earliest-first (so a split re-converges on
    the ORIGINAL chat that carries the history)."""
    a = store.chat_for_pane(_pane(), now=NOW)["chat_id"]
    # force a second chat under the SAME identity (the split state) by clearing pane_registry
    reg = store._load_pane_registry(); reg.get("panes", {}).clear(); store._save_pane_registry(reg)
    # directly reserve a later id under the same identity to emulate the erroneous second mint
    later = ids.new_chat_id(meta={"pane_id": _pane()["pane_id"], "identity": store._identity_key(_pane())})
    found = ids.find_by_identity(store._identity_key(_pane()))
    assert a in found and later in found
    assert found.index(a) < found.index(later), "earliest (original) chat first"


def test_recovered_chat_reseeds_dedup_so_no_duplicate_turns(chatdir):
    """After chat_for_pane recovers a chat (pane_registry entry lost), its assistant dedup state is
    rebuilt from the .md — so re-appending a turn the file already holds is skipped, not duplicated
    (the 'Hi there!/Done.' doubling seen live after a rapid-restart recovery)."""
    p = _pane()
    store.chat_for_pane(p, now=NOW)
    store.append_assistant_message(p, "Hi there!", now=NOW)
    store.append_assistant_message(p, "Done.", now=NOW)
    # lose the pane_registry entry (and its dedup hashes) — the race
    reg = store._load_pane_registry(); reg.get("panes", {}).clear(); store._save_pane_registry(reg)
    # recover, then the sweep re-presents the same two replies
    store.chat_for_pane(p, now=NOW)
    r1 = store.append_assistant_message(p, "Hi there!", now=NOW)
    r2 = store.append_assistant_message(p, "Done.", now=NOW)
    assert r1.get("appended") is False and r2.get("appended") is False, "must dedup against the .md"
    body = next(chatdir.glob("chat_*.md")).read_text(encoding="utf-8")
    assert body.count("Hi there!") == 1 and body.count("Done.") == 1, "no duplicated turns"


def test_status_line_re_hides_stored_spinner_and_tool_summary_leaks():
    """Read-time hygiene: status / tool-activity lines a streaming capture left inside a stored
    turn are dropped by `_STATUS_LINE_RE` so the Current Live Sessions Conversation never shows the
    working spinner (✢ Determining… · ↓ N tokens) or the collapsed tool summary ("Reading 2 files,
    running 1 shell command…") — even for history written before the parser was fixed."""
    hide = [
        "✢ Determining… (17s · ↓ 408 tokens)",
        "✶ Determining… (35s · ↓ 1.1k tokens · thinking with high effort)",
        "· Spelunking…",
        "✽ Actualizing…",
        "Reading 1 file…",
        "Reading 2 files, running 1 shell command…",
        "Reading 6 files, running 5 shell commands…",
        "Running 1 shell command…",
    ]
    keep = [
        "I'll read the two files now and report back.",
        "Here are 3 of the tests that fail.",
        "- First bullet point about the design.",
        "This reads 2 files and runs a command, then stops.",
        "42 files matched your query.",
    ]
    for s in hide:
        assert store._STATUS_LINE_RE.match(s.strip()), f"leak NOT hidden: {s!r}"
    for p in keep:
        assert not store._STATUS_LINE_RE.match(p.strip()), f"real prose hidden: {p!r}"
