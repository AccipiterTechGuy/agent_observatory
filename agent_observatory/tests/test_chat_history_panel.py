"""chat_history panel — read-only browse API (list_chats / read_chat).

P1 of the chat-history-panel build (docs/chat_history_panel_plan.md). These exercise the
filesystem-reading store functions directly against a temp CHAT_HISTORY_DIR, plus the parse
helpers (frontmatter + section splitting) that back the GET /api/chat_history[/{id}] endpoints.
"""
from __future__ import annotations

import asyncio

import pytest

from chat_history import store
from observatory import config


def _write_chat(root, chat_id, runtime, pane_id, *, user_lines=(), asst_lines=(), cwd="/work"):
    """Hand-author a chat .md in the exact on-disk shape store writes (frontmatter + sections)."""
    fm = [
        "---",
        f"chat_id: {chat_id}",
        f"created_at: 2026-06-19T14:00:00+03:00",
        f"pane_id: {pane_id}",
        f"addr: {pane_id}",
        f"runtime: {runtime}",
        "command: " + runtime,
        f"cwd: {cwd}",
        "---",
        "",
        f"# Chat {chat_id}",
        "",
    ]
    body = []
    # interleave a couple of turns
    for i, u in enumerate(user_lines):
        body += [f"## 2026-06-19 14:0{i}:00 Europe/Athens - user", "", u, ""]
    for i, a in enumerate(asst_lines):
        body += [f"## 2026-06-19 14:1{i}:00 Europe/Athens - assistant", "", a, ""]
    (root / f"{chat_id}.md").write_text("\n".join(fm + body), encoding="utf-8")


@pytest.fixture
def chat_dir(tmp_path, monkeypatch):
    root = tmp_path / "chat_history"
    root.mkdir()
    monkeypatch.setattr(config, "CHAT_HISTORY_DIR", root)
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", True)
    return root


def test_list_chats_newest_first_and_capped(chat_dir):
    # ids embed the mint timestamp; name-desc == chronological-desc
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("oldest",))
    _write_chat(chat_dir, "chat_20260619_140500_bbbbbbbb", "codex", "p2", user_lines=("middle",))
    _write_chat(chat_dir, "chat_20260619_141000_cccccccc", "opencode", "p3", user_lines=("newest",))
    rows = store.list_chats(limit=5)
    assert [r["chat_id"][-8:] for r in rows] == ["cccccccc", "bbbbbbbb", "aaaaaaaa"]
    assert rows[0]["runtime"] == "opencode" and rows[0]["preview"] == "newest"
    # limit honoured
    assert len(store.list_chats(limit=2)) == 2
    # cap=20 clamps an over-large limit (no explosion); also limit<=0 -> []
    assert len(store.list_chats(limit=999)) == 3
    assert store.list_chats(limit=0) == []


def test_list_chats_metadata_fields(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1",
                user_lines=("hello there",), asst_lines=("hi back",), cwd="/srv/x")
    (row,) = store.list_chats(limit=5)
    assert row["runtime"] == "claude"
    assert row["pane_id"] == "p1"
    assert row["cwd"] == "/srv/x"
    assert row["preview"] == "hello there"     # first USER line
    assert row["turns"] == 2                    # 1 user + 1 assistant
    assert row["bytes"] > 0 and row["lines"] > 0


def test_read_chat_returns_markdown_and_turns(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "codex", "p9",
                user_lines=("do X",), asst_lines=("did X",))
    rec = store.read_chat("chat_20260619_140000_aaaaaaaa")
    assert rec is not None
    assert rec["runtime"] == "codex"
    assert rec["markdown"].startswith("---")
    roles = [t["role"] for t in rec["turns_detail"]]
    assert roles == ["user", "assistant"]
    assert rec["turns_detail"][0]["text"] == "do X"
    assert rec["turns_detail"][1]["text"] == "did X"


def test_read_chat_unknown_and_invalid_id(chat_dir):
    assert store.read_chat("chat_20260619_140000_deadbeef") is None   # well-formed, absent
    assert store.read_chat("../etc/passwd") is None                   # invalid id -> None (no raise)
    assert store.read_chat("") is None


def test_preview_falls_back_to_assistant_when_no_user(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "grok", "p1", asst_lines=("only assistant",))
    (row,) = store.list_chats(limit=5)
    assert row["preview"] == "only assistant"


def test_quoted_frontmatter_scalar_is_decoded(chat_dir):
    # an odd cwd is JSON-quoted by _yaml_scalar; the parser must decode it
    root = chat_dir
    (root / "chat_20260619_140000_aaaaaaaa.md").write_text(
        '---\nchat_id: chat_20260619_140000_aaaaaaaa\nruntime: claude\npane_id: p1\n'
        'cwd: "/weird path: with colon"\n---\n\n# Chat x\n\n'
        '## 2026-06-19 14:00:00 Europe/Athens - user\n\nhi\n', encoding="utf-8")
    rec = store.read_chat("chat_20260619_140000_aaaaaaaa")
    assert rec["cwd"] == "/weird path: with colon"


def test_h2_inside_reply_is_not_misparsed_as_a_turn(chat_dir):
    # an assistant reply that itself contains a markdown H2 ending in " - user" must NOT split
    # into a spurious turn — only the real "## <ts> <zone> - role" headings start a turn.
    root = chat_dir
    (root / "chat_20260619_140000_aaaaaaaa.md").write_text(
        "---\nchat_id: chat_20260619_140000_aaaaaaaa\nruntime: claude\npane_id: p1\n---\n\n"
        "# Chat x\n\n"
        "## 2026-06-19 14:00:00 Europe/Athens - assistant\n\n"
        "Here is a recap:\n## Notes - user\nthat heading is part of my prose\n\n",
        encoding="utf-8")
    rec = store.read_chat("chat_20260619_140000_aaaaaaaa")
    assert [t["role"] for t in rec["turns_detail"]] == ["assistant"]   # exactly ONE real turn
    assert "## Notes - user" in rec["turns_detail"][0]["text"]         # the H2 stayed in the body


def test_disabled_returns_empty(chat_dir, monkeypatch):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    monkeypatch.setattr(config, "CHAT_HISTORY_ENABLED", False)
    assert store.list_chats(limit=5) == []
    assert store.read_chat("chat_20260619_140000_aaaaaaaa") is None


# ---- P3: inject store helpers (format_for_inject / plain_transcript) ----------------------

def test_format_for_inject_full(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1",
                user_lines=("do X please",), asst_lines=("did X",))
    out = store.format_for_inject("chat_20260619_140000_aaaaaaaa")
    assert out is not None
    assert "===== injected history: chat_20260619_140000_aaaaaaaa (claude," in out["text"]
    assert "[user] do X please" in out["text"]
    assert "[assistant] did X" in out["text"]
    assert out["text"].rstrip().endswith("===== end injected history =====")
    assert out["chars"] == len(out["text"]) and out["compacted"] is False


def test_format_for_inject_with_body_is_compacted(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "codex", "p1", user_lines=("x",))
    out = store.format_for_inject("chat_20260619_140000_aaaaaaaa", body="- key point", compacted=True)
    assert "injected history (compacted): chat_20260619_140000_aaaaaaaa (codex," in out["text"]
    assert "- key point" in out["text"]
    assert "[user]" not in out["text"]          # body verbatim — NOT the raw turns
    assert out["compacted"] is True


def test_format_for_inject_unknown(chat_dir):
    assert store.format_for_inject("chat_20260619_140000_deadbeef") is None
    assert store.format_for_inject("../bad") is None


def test_plain_transcript_and_tail_cap(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1",
                user_lines=("first message",), asst_lines=("reply text",))
    t = store.plain_transcript("chat_20260619_140000_aaaaaaaa")
    assert "user: first message" in t and "assistant: reply text" in t
    capped = store.plain_transcript("chat_20260619_140000_aaaaaaaa", max_chars=12)
    assert capped.startswith("[…earlier conversation truncated…]")
    assert capped.endswith(t[-12:])             # kept the most-recent 12 chars
    assert store.plain_transcript("chat_20260619_140000_deadbeef") is None


# ---- P3: POST /api/chat_history/{id}/inject endpoint -------------------------------------

def _post_inject(chat_id, body):
    import importlib
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post("/api/chat_history/" + chat_id + "/inject", json=body)

    return asyncio.run(_go())


@pytest.fixture
def inject_env(chat_dir, monkeypatch):
    """A live pane 'P1' (claude) + one chat; every PTY write is captured, never sent to ptyd."""
    from observatory import actions, holo_terminal
    sends = []
    monkeypatch.setattr(actions.ptyd_client, "input",
                        lambda sid, data, source=None, atomic=False: (sends.append((sid, data)), {"ok": True})[1])
    monkeypatch.setattr(holo_terminal, "list_panes",
                        lambda: [{"addr": "P1", "pane_id": "P1", "command": "claude"}])
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "P1",
                user_lines=("hello agent",), asst_lines=("hi human",))
    return sends


def test_inject_requires_pane_id(inject_env):
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"mode": "full"})
    assert r.status_code == 400 and inject_env == []


def test_inject_bad_mode(inject_env):
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "weird"})
    assert r.status_code == 400 and inject_env == []


def test_inject_unknown_chat(inject_env):
    r = _post_inject("chat_20260619_140000_deadbeef", {"pane_id": "P1", "mode": "full"})
    assert r.status_code == 404 and inject_env == []


def test_inject_full_sends_bracketed_paste_no_enter(inject_env):
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "full"})
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["sent"] is True and j["mode"] == "full"
    assert len(inject_env) == 1                       # ONE write, no trailing Enter
    sid, data = inject_env[0]
    assert sid == "P1"
    assert data.startswith(b"\x1b[200~") and data.endswith(b"\x1b[201~")   # bracketed paste
    assert b"[user] hello agent" in data and b"[assistant] hi human" in data


def test_inject_full_too_large_413(inject_env, monkeypatch):
    monkeypatch.setattr(config, "CHAT_HISTORY_INJECT_MAX_CHARS", 5)
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "full"})
    assert r.status_code == 413 and inject_env == []   # nothing typed into the pane


def test_inject_compact_409_when_no_lab(inject_env, monkeypatch):
    # A10: the inject handler lives in api/chat_history.py, so the LAB compactor must be
    # patched THERE — `app._lab_compact` is only a re-export and patching it would leave the
    # real compactor running (the test would silently stop testing).
    from api import chat_history as chat_history_api
    async def _no_lab(convo):
        raise chat_history_api._LabUnavailable("no Local LLM loaded")
    monkeypatch.setattr(chat_history_api, "_lab_compact", _no_lab)
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "compact"})
    assert r.status_code == 409 and inject_env == []


def test_write_compacted_file_creates_sidecar_original_untouched(chat_dir):
    cid = "chat_20260619_140000_aaaaaaaa"
    _write_chat(chat_dir, cid, "claude", "p1", user_lines=("do the thing",), asst_lines=("did it",))
    original_before = (chat_dir / f"{cid}.md").read_text(encoding="utf-8")
    r = store.write_compacted_file(cid, "  ### Briefing\n- goal: X\n- done: Y  ")
    assert r["ok"] is True and r["compacted_at"]
    # a SEPARATE _compacted.md sidecar was written…
    assert r["file"] == f"{cid}_compacted.md"
    sidecar = chat_dir / f"{cid}_compacted.md"
    assert sidecar.is_file()
    stext = sidecar.read_text(encoding="utf-8")
    assert "### Briefing" in stext and f"source: {cid}.md" in stext and "kind: compacted" in stext
    # …and the ORIGINAL is byte-for-byte unchanged
    assert (chat_dir / f"{cid}.md").read_text(encoding="utf-8") == original_before
    # the sidecar does NOT appear as its own row, but the chat is flagged has_compacted
    rows = store.list_chats(limit=5)
    assert len(rows) == 1 and rows[0]["chat_id"] == cid
    assert rows[0]["has_compacted"] is True and rows[0]["compacted_at"] == r["compacted_at"]
    # the saved briefing reads back clean (frontmatter + title stripped)
    assert store.compacted_briefing(cid) == "### Briefing\n- goal: X\n- done: Y"
    assert store.has_compacted(cid) is True


def test_write_compacted_file_guards(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    assert store.write_compacted_file("chat_20260619_140000_aaaaaaaa", "   ")["ok"] is False   # empty
    assert store.write_compacted_file("../etc/passwd", "x")["ok"] is False                     # invalid id
    assert store.write_compacted_file("chat_20260619_140000_deadbeef", "x")["ok"] is False     # unknown
    assert store.compacted_briefing("chat_20260619_140000_deadbeef") is None                   # none → None
    assert store.has_compacted("chat_20260619_140000_aaaaaaaa") is False


def test_compacted_sidecar_follows_rename_and_delete(chat_dir):
    cid = "chat_20260619_140000_aaaaaaaa"
    _write_chat(chat_dir, cid, "claude", "p1", user_lines=("hi",))
    store.write_compacted_file(cid, "brief text")
    assert (chat_dir / f"{cid}_compacted.md").is_file()
    # rename → BOTH the original and the sidecar get the new prefix
    store.set_chat_name(cid, "kalmari")
    assert (chat_dir / f"kalmari_{cid}.md").is_file()
    assert (chat_dir / f"kalmari_{cid}_compacted.md").is_file()
    assert not (chat_dir / f"{cid}_compacted.md").exists()
    assert store.has_compacted(cid) is True                    # still found by suffix
    assert store.compacted_briefing(cid) == "brief text"
    # delete the chat → the sidecar goes too (no orphan summary)
    store.delete_chat(cid)
    assert not list(chat_dir.glob(f"*{cid}*.md"))


def test_compaction_text_prefers_content_falls_back_to_reasoning():
    import app
    # normal: content present
    d = {"choices": [{"message": {"content": "  the briefing  ", "reasoning_content": "scratch"}}]}
    assert app._compaction_text(d) == "the briefing"
    # thinking model emptied content → fall back to reasoning so we don't fail
    d2 = {"choices": [{"message": {"content": "", "reasoning_content": "  fallback brief  "}}]}
    assert app._compaction_text(d2) == "fallback brief"
    # both empty / malformed → ""
    assert app._compaction_text({"choices": [{"message": {"content": "", "reasoning_content": ""}}]}) == ""
    assert app._compaction_text({}) == ""


def test_inject_compact_502_on_model_failure(inject_env, monkeypatch):
    from api import chat_history as chat_history_api
    async def _boom(convo):
        raise RuntimeError("Local LLM returned an empty compaction")
    monkeypatch.setattr(chat_history_api, "_lab_compact", _boom)
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "compact"})
    assert r.status_code == 502 and inject_env == []   # model failed → pane NOT typed into


def test_inject_compact_success_saves_sidecar_and_pastes_briefing(inject_env, monkeypatch, chat_dir):
    from api import chat_history as chat_history_api
    async def _fake_lab(convo):
        assert "hello agent" in convo                  # the conversation was fed to the compactor
        return "- user wanted X\n- agent did X"
    monkeypatch.setattr(chat_history_api, "_lab_compact", _fake_lab)
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "compact"})
    assert r.status_code == 200 and r.json()["mode"] == "compact"
    sid, data = inject_env[0]
    assert b"injected history (compacted)" in data
    assert b"- user wanted X" in data
    assert data.startswith(b"\x1b[200~")
    # Compact also SAVED a _compacted sidecar (original untouched)
    assert (chat_dir / "chat_20260619_140000_aaaaaaaa_compacted.md").is_file()
    assert store.compacted_briefing("chat_20260619_140000_aaaaaaaa") == "- user wanted X\n- agent did X"


def test_inject_compacted_pastes_saved_sidecar_without_lab(inject_env, monkeypatch):
    # pre-save a compaction, then mode="compacted" must inject it with NO _lab_compact call
    store.write_compacted_file("chat_20260619_140000_aaaaaaaa", "SAVED briefing line")
    from api import chat_history as chat_history_api
    async def _boom(convo):
        raise AssertionError("the LAB must NOT be called for mode=compacted")
    monkeypatch.setattr(chat_history_api, "_lab_compact", _boom)
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "compacted"})
    assert r.status_code == 200 and r.json()["mode"] == "compacted"
    sid, data = inject_env[0]
    assert b"SAVED briefing line" in data and data.startswith(b"\x1b[200~")


def test_inject_compacted_404_when_no_sidecar(inject_env):
    # no _compacted file exists for this chat → 404, nothing typed
    r = _post_inject("chat_20260619_140000_aaaaaaaa", {"pane_id": "P1", "mode": "compacted"})
    assert r.status_code == 404 and inject_env == []


# ---- P4: delete (store.delete_chat + DELETE endpoint with refuse-while-live gate) --------

def test_delete_chat_unlinks_and_is_idempotent(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    assert (chat_dir / "chat_20260619_140000_aaaaaaaa.md").is_file()
    r1 = store.delete_chat("chat_20260619_140000_aaaaaaaa")
    assert r1["ok"] is True and r1["deleted"] is True
    assert not (chat_dir / "chat_20260619_140000_aaaaaaaa.md").exists()
    r2 = store.delete_chat("chat_20260619_140000_aaaaaaaa")     # already gone → still ok, deleted False
    assert r2["ok"] is True and r2["deleted"] is False


def test_delete_chat_rejects_invalid_id(chat_dir):
    r = store.delete_chat("../etc/passwd")
    assert r["ok"] is False and r["deleted"] is False           # no unlink outside the dir, no raise


def _delete(chat_id):
    import importlib
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.delete("/api/chat_history/" + chat_id)

    return asyncio.run(_go())


def test_delete_endpoint_unknown_404(chat_dir):
    assert _delete("chat_20260619_140000_deadbeef").status_code == 404


def test_delete_endpoint_refuses_while_pane_live(chat_dir, monkeypatch):
    import app
    from observatory import holo_terminal
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "LIVEPANE", user_lines=("hi",))
    monkeypatch.setattr(holo_terminal, "list_panes_rich",
                        lambda: [{"pane_id": "LIVEPANE"}])           # the chat's pane is live
    r = _delete("chat_20260619_140000_aaaaaaaa")
    assert r.status_code == 409
    assert (chat_dir / "chat_20260619_140000_aaaaaaaa.md").is_file()  # NOT deleted


def test_delete_endpoint_deletes_when_pane_closed(chat_dir, monkeypatch):
    from observatory import holo_terminal
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "GHOSTPANE", user_lines=("hi",))
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [])  # pane is gone (closed)
    r = _delete("chat_20260619_140000_aaaaaaaa")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert not (chat_dir / "chat_20260619_140000_aaaaaaaa.md").exists()


# ---- rename: store.set_chat_name + PATCH endpoint -----------------------------------------

def test_set_chat_name_sets_clears_and_preserves_body(chat_dir):
    cid = "chat_20260619_140000_aaaaaaaa"
    _write_chat(chat_dir, cid, "claude", "p1", user_lines=("hello world",), asst_lines=("hi back",))
    body_before = (chat_dir / f"{cid}.md").read_text(encoding="utf-8").split("\n---", 1)[1]
    # SET → file is RENAMED to a <slug>_<chat_id>.md prefix; the chat_id suffix is untouched
    r = store.set_chat_name(cid, "  My  Important   Chat  ")
    assert r["ok"] is True and r["name"] == "My Important Chat"        # collapsed + stripped
    assert r["file"] == f"my_important_chat_{cid}.md"                  # slug PREFIX on the file
    assert (chat_dir / f"my_important_chat_{cid}.md").is_file()
    assert not (chat_dir / f"{cid}.md").exists()                      # old canonical name gone
    # resolved by suffix regardless of the prefix
    rec = store.read_chat(cid)
    assert rec["name"] == "My Important Chat"
    assert rec["markdown"].split("\n---", 1)[1] == body_before        # BODY byte-preserved
    assert "hello world" in rec["markdown"] and "hi back" in rec["markdown"]
    assert store.list_chats(limit=5)[0]["name"] == "My Important Chat"
    # CLEAR → file goes BACK to canonical, name key dropped, row falls back to preview
    r2 = store.set_chat_name(cid, "   ")
    assert r2["ok"] is True and r2["name"] == "" and r2["file"] == f"{cid}.md"
    assert (chat_dir / f"{cid}.md").is_file()
    assert not (chat_dir / f"my_important_chat_{cid}.md").exists()
    assert store.read_chat(cid)["name"] == ""
    assert "name:" not in store.read_chat(cid)["markdown"].split("\n---")[0]


def test_rename_keeps_logging_into_the_renamed_file(chat_dir):
    """The load-bearing guarantee: after a rename, NEW messages append to the PREFIXED file — no
    duplicate canonical chat_<id>.md is ever forked."""
    cid = "chat_20260619_140000_aaaaaaaa"
    _write_chat(chat_dir, cid, "claude", "p1", user_lines=("first",))
    store.set_chat_name(cid, "kalmari")
    assert (chat_dir / f"kalmari_{cid}.md").is_file()
    # a live pane keeps logging by chat_id → must land in the prefixed file, not a new canonical one
    pane = {"pane_id": "p1", "pid": 1, "process_start_time": 1, "runtime": "claude", "cwd": "/x"}
    store._append_section(cid, "2026-06-19 14:05:00 UTC - user", "second message")
    assert not (chat_dir / f"{cid}.md").exists()                      # NO forked canonical file
    rec = store.read_chat(cid)
    assert "first" in rec["markdown"] and "second message" in rec["markdown"]
    # only ONE file matches this chat id
    assert len(list(chat_dir.glob(f"*{cid}.md"))) == 1


def test_rename_self_heals_orphan_duplicate(chat_dir):
    # simulate a power-loss-mid-rename leaving BOTH canonical + prefixed files; a rename must
    # converge to exactly ONE file (self-heal), never bounce between them.
    cid = "chat_20260619_140000_aaaaaaaa"
    _write_chat(chat_dir, cid, "claude", "p1", user_lines=("hi",))
    (chat_dir / f"stale_{cid}.md").write_text((chat_dir / f"{cid}.md").read_text(encoding="utf-8"), encoding="utf-8")
    assert len(list(chat_dir.glob(f"*{cid}.md"))) == 2          # orphan present
    r = store.set_chat_name(cid, "final")
    assert r["ok"] is True and r["file"] == f"final_{cid}.md"
    files = list(chat_dir.glob(f"*{cid}.md"))
    assert len(files) == 1 and files[0].name == f"final_{cid}.md"   # converged to one


def test_list_sort_is_prefix_agnostic(chat_dir):
    # name-prefixing must NOT reshuffle chronological order (sort by embedded chat id, not filename)
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("old",))
    _write_chat(chat_dir, "chat_20260619_150000_bbbbbbbb", "codex", "p2", user_lines=("new",))
    store.set_chat_name("chat_20260619_150000_bbbbbbbb", "aaa first alphabetically")  # slug sorts FIRST
    ids_in_order = [c["chat_id"][-8:] for c in store.list_chats(limit=5)]
    assert ids_in_order == ["bbbbbbbb", "aaaaaaaa"]   # newest first, prefix ignored


def test_set_chat_name_caps_length(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    r = store.set_chat_name("chat_20260619_140000_aaaaaaaa", "x" * 200)
    assert r["ok"] is True and len(r["name"]) == 80


def test_set_chat_name_rejects_invalid_and_unknown(chat_dir):
    assert store.set_chat_name("../etc/passwd", "x")["ok"] is False          # invalid id, no raise
    assert store.set_chat_name("chat_20260619_140000_deadbeef", "x")["ok"] is False  # unknown


def test_set_chat_name_with_odd_chars_keeps_frontmatter_parseable(chat_dir):
    # a name with a colon/quote must round-trip via _yaml_scalar's JSON-quoting
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    store.set_chat_name("chat_20260619_140000_aaaaaaaa", 'weird: "name" / v2')
    rec = store.read_chat("chat_20260619_140000_aaaaaaaa")
    assert rec["name"] == 'weird: "name" / v2'
    assert rec["runtime"] == "claude"      # other frontmatter still parses


def _patch(chat_id, body):
    import importlib
    import httpx
    appmod = importlib.import_module("app")

    async def _go():
        transport = httpx.ASGITransport(app=appmod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.patch("/api/chat_history/" + chat_id, json=body)

    return asyncio.run(_go())


def test_rename_endpoint_sets_name(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    r = _patch("chat_20260619_140000_aaaaaaaa", {"name": "Release notes draft"})
    assert r.status_code == 200 and r.json()["name"] == "Release notes draft"
    assert store.read_chat("chat_20260619_140000_aaaaaaaa")["name"] == "Release notes draft"


def test_rename_endpoint_works_while_pane_live(chat_dir, monkeypatch):
    # rename is non-destructive → NOT gated on live (unlike delete)
    from observatory import holo_terminal
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "LIVEPANE", user_lines=("hi",))
    monkeypatch.setattr(holo_terminal, "list_panes_rich", lambda: [{"pane_id": "LIVEPANE"}])
    r = _patch("chat_20260619_140000_aaaaaaaa", {"name": "live rename ok"})
    assert r.status_code == 200 and r.json()["name"] == "live rename ok"


def test_rename_endpoint_bad_body_and_unknown(chat_dir):
    _write_chat(chat_dir, "chat_20260619_140000_aaaaaaaa", "claude", "p1", user_lines=("hi",))
    assert _patch("chat_20260619_140000_aaaaaaaa", {}).status_code == 400          # no name key
    assert _patch("chat_20260619_140000_aaaaaaaa", {"name": 5}).status_code == 400  # non-string
    assert _patch("chat_20260619_140000_deadbeef", {"name": "x"}).status_code == 404
    assert _patch("..%2f..%2fetc%2fpasswd", {"name": "x"}).status_code == 404
